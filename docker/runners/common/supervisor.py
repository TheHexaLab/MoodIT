#!/usr/bin/env python3
"""Superviseur de notation MoodIT (#116) — processus de CONFIANCE du conteneur runner.

Tourne en root dans un conteneur jetable (réseau coupé, /box, /tmp et /dev/shm en tmpfs bornés,
plus /dev/mqueue, monté par Docker — seuls points d'écriture de l'UID étudiant, les images
n'ayant aucun autre emplacement monde-inscriptible ; /tmp, /dev/shm et /dev/mqueue sont vidés
entre deux cas, cf. purge_shared_dirs).
Le code étudiant, lui, ne tourne JAMAIS en root : chaque cas est exécuté sous l'UID `student`,
le harnais du prof tournant dans un AUTRE processus (le noteur), sources verrouillées en 700 root.
Les fichiers du noteur (sources, binaire, sorties de compilation, grader.err) vivent sur un
quatrième tmpfs, /opt/moodit/prive/noteur, sous un parent que l'UID étudiant ne traverse pas, à
compteur d'inodes séparé (GRADER_PRIVATE).

Modèle de confiance :
  - INTÉGRITÉ  : un cas est RÉUSSI si, et seulement si, le NONCE du cas paraît sur le stderr du
    NOTEUR — un programme séparé, sous un UID séparé, dans lequel aucun code soumis ne tourne.
    Tout le reste vaut échec (fail-closed). C'est LA garantie : sans le nonce, que le code
    soumis ne détient pas, aucun verdict « réussi » ne se forge.
  - CANARIS : défense en PROFONDEUR. Deux par soumission (un qui doit réussir, un qui doit
    échouer, valeurs tirées au sort à l'exécution) : ils attrapent un forgeage AVEUGLE et
    vérifient que la chaîne tranche encore dans les deux sens. Les distinguer d'un cas réel est
    rendu COÛTEUX (ordre mélangé, noms et inodes des dossiers de cas aléatoires, fichiers du
    noteur hors de portée), pas impossible : un code qui tourne dans le même conteneur garde
    des canaux résiduels connus (cf. canary_verdict). Un code qui reconnaît un canari n'y gagne
    au mieux que « indetermines », jamais un « réussi » forgé.
  - CONFIDENTIALITÉ : le harnais et le nonce ne sont PAS dans le processus du code soumis. Les
    sources appartiennent de plus à root en 700 dès leur extraction, et le processus étudiant
    reçoit EACCES s'il tente de les lire.
  - DÉTECTION  : il n'y en a pas, et c'est le propos. Le harnais et le nonce n'entrent dans
    aucun processus ni fichier que le code soumis puisse atteindre : il n'y a rien à
    surveiller. Les événements restants portent sur l'INFRASTRUCTURE (budget_depasse,
    espace_sature, noteur_sature, erreur_superviseur), sur les canaris, plus la trace de routine des
    compilations rejouées (compilation_rejouee, echec_compilation_rejoue).

Deux MODES (job.json) :
  - « evaluate » (défaut) : notation des langages COMPILÉS décrite ci-dessus
    (/box/cases/<i>/src/…, recopiés aussitôt sous un nom aléatoire, dans un ordre tiré au
    sort, cf. hide_case_dirs ;
    résultats alignés sur l'ordre des cas + événements).
  - « exec » : exécution GÉNÉRIQUE d'un programme assemblé (/box/src/…) — reprend le rôle de
    Piston pour les interprétés/SQL/vues (programmes RPC 2-processus à nonce, inchangés) et pour
    le bouton « Exécuter » de tous les langages. Tout y tourne sous l'UID étudiant (le noteur
    assemblé embarque sa propre protection : nonce, auto-suppression), compilation comprise
    pour les langages qui en ont une (preexec_student_compile : jamais root, le compilateur
    obéit à un texte choisi par l'étudiant). /box reste root 0755 ; les sorties sont écrites
    dans /box/.sorties (root, 0700). Sortie : {compile?, run} à la Piston.

Entrée  : job.json + les sources, copiés par execution-service AVANT le démarrage dans
          /opt/moodit/staging (sentinelle .ready en dernier), puis déplacés ici dans le
          tmpfs /box par wait_for_files().
Sortie  : UN objet JSON sur stdout.
Le protocole côté Java vit dans execution-service/…/sandbox/ ; garder les deux en phase.
"""

import bisect
import collections
import itertools
import errno
import functools
import hashlib
import json
import os
import random
import secrets
import re
# `resource` est POSIX : absent sous Windows, l environnement de dev du projet. Les
# fonctions qui posent des rlimits ne tournent que DANS le conteneur (Linux) ; proteger
# l import permet de rejouer les tests unitaires du superviseur en local, sans Docker.
try:
    import resource
except ImportError:  # Windows : les preexec_fn ne sont jamais appeles hors conteneur
    resource = None
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time

BOX = "/box"
STUDENT_NAME = "student"
# UID/GID de l'étudiant : valeurs des images, RANDOMISÉES au démarrage par
# randomize_student_uid() — voir sa docstring (RLIMIT_NPROC est un budget PARTAGÉ entre
# conteneurs quand l'UID est le même).
STUDENT_UID = 1300
STUDENT_GID = 1300
# Plage du tirage (bornes [début, fin[) : fin − 1 est le dernier UID étudiant, et le noteur prend
# UID + 1 — d'où le « − 2 », qui garde les deux sous 2³¹ (aucun outil ne les lit signés).
STUDENT_UID_RANGE = (1 << 24, (1 << 31) - 2)
READY_WAIT_S = 30
COMPILE_TIMEOUT_S = 90
# Inventaire de l'API (javap, réflexion C#, clang en C/C++ — deux lectures par cas : code soumis
# puis instanciations du noteur) : s'ajoute au pire cas, donc borné court.
LIST_TIMEOUT_S = 5
# Outils C/C++ autour des deux compilations, bornés court eux aussi et budgétés par
# DockerEvaluator (miroir dans core, ExecutionClient) : la sonde des noms réservés (`gcc
# -fsyntax-only`, plusieurs sondes au plus dans ce délai TOTAL par cas) et `nm` sur le binaire
# soumis (par cas).
C_PROBE_BUDGET_S = 20
NM_TIMEOUT_S = 10
JAVAP_CAP = 2 * 1024 * 1024     # sortie de javap relue en entier jusqu'à 2 Mio (cf. run_java_rpc)
DEFAULT_RUN_TIMEOUT_S = 10
MAX_RUN_TIMEOUT_S = 60
# Plancher du temps limite des langages à MACHINE VIRTUELLE (JVM, mono) : leur démarrage prend
# couramment 2 à 5 s. Mode notation (Java, C#) et mode exec (Java, compilation JEP 330 dans la
# fenêtre de run) ; miroir côté execution-service.
VM_FLOOR_S = 10
# Début du libellé d'une sortie TRONQUÉE, le même partout (read_capped, la pompe bornée,
# bound_json). ExecutionService.SUPERVISOR_TRUNCATION_MARKER le cherche OCTET POUR OCTET dans
# le dump SQL : le changer ici exige de changer le miroir Java.
TRUNCATION_MARKER = "(sortie tronquée au milieu"
OUTPUT_CAP = 64 * 1024          # tronque ce qu'on relit des sorties capturées
FSIZE_LIMIT = 32 * 1024 * 1024  # borne les fichiers écrits par le processus étudiant
# Plafond des fichiers de sortie, miroir de FSIZE_LIMIT : ils sont désormais écrits par
# ROOT (qui n'est pas soumis à la rlimit de l'étudiant), donc la borne doit être ici.
OUTPUT_FILE_CAP = FSIZE_LIMIT
PUMP_JOIN_S = 10                # attente bornée des pompes de sortie après la mort
PUMP_SWEEP_JOIN_S = 1           # attente APRÈS le balayage de secours (tube libéré)
# Queue conservée quand la sortie dépasse le plafond : CALÉE sur la fenêtre de queue de
# read_capped, pour que tout ce que la pompe garde soit effectivement relu.
PUMP_TAIL_BYTES = OUTPUT_CAP // 2

class ExitState:
    """Capture des sorties d'UN cas : des octets ont-ils été perdus (tmpfs saturé) ?

    `lost` est posé quand une sortie de COMPILATION ou d'OUTIL (pompes de run_proc) n'a pas pu
    être écrite, ou quand le stderr de l'étudiant du couple n'a pas pu être ouvert ou fermé
    (run_pair) : des fichiers de /box, que le code soumis peut remplir — cause « espace ».
    Il l'est aussi, par les mêmes `except OSError`, quand le LANCEMENT lui-même échoue (fork en
    ENOMEM/EAGAIN, exec) ou qu'une OSError suit le lancement (balayage, purge) : cas quasi
    inatteignable (UID étudiant balayé avant chaque lancement, RLIMIT_NPROC sous la limite de
    PID du conteneur), classé « espace » comme le reste, avec un détail qui le dit.
    Il l'est aussi, avec `grader_err_capped`, quand le noteur n'a pas rendu de jeton et que
    `grader.err` est au plafond FSIZE_LIMIT (note_grader_output_lost), quel que soit son code
    de sortie : c'est alors le HARNAIS qui a trop écrit sur sa sortie d'erreur (le runtime du
    noteur borne à GRADER_RELAY_CAP tout texte qu'il relaie du code soumis) — même
    traitement, détail qui le dit. Le noteur ignore SIGXFSZ (demote_grader) : l'écriture échoue
    en EFBIG au lieu de le tuer, dans tous les langages ; selon le langage, le noteur sort
    ensuite en 0 (C, Go…) ou en 1 (`eprintln!` panique en Rust, IOException en C#).
    `grader_lost` est posé quand la perte a eu lieu sur le tmpfs du NOTEUR (GRADER_PRIVATE) :
    ENOSPC/EDQUOT sur ses sorties de compilation ou sur `grader.err`, compilation du noteur
    en échec sur ce tmpfs saturé (note_grader_build_saturation), ou noteur sorti en 0 sans
    que son nonce paraisse sur `grader.err` sous le plafond (note_grader_output_lost). Seuls
    root et le noteur écrivent sur ce tmpfs : c'est une panne de PLATEFORME, cause
    « interrompu » (cf. note_grader_fs_full). L'écriture d'une de ses SOURCES (write_private)
    ne pose pas cet état : elle lève une OSError portant son chemin, que exception_cause rend
    « interrompu » dans la boucle de main. Le verdict, lui, ne passe pas par les pompes : il est le nonce
    sur `grader.err`, fichier que seul le noteur écrit. Sans ces états, un cas tombé sur un
    tmpfs plein sortait « Le harnais a renvoyé faux » — et, sur un canari, en accusation de
    falsification pour une simple saturation.

    C'est un OBJET remplacé à chaque cas, et non un drapeau global : les pompes de sortie
    peuvent SURVIVRE à leur run_proc, et un global aurait été repositionné par une pompe
    retardataire pendant le cas SUIVANT — désarmant la détection de forgeage sur un cas où
    rien n'avait saturé. Une pompe retardataire n'écrit que dans l'état de SON cas."""

    def __init__(self, case_index=None):
        self.lost = False
        # `lost` vient de `grader.err` au plafond FSIZE_LIMIT : le harnais a trop écrit.
        self.grader_err_capped = False
        self.grader_lost = False
        self.case = case_index
        # Un processus du cas est mort PAR SIGNAL (OOM du cgroup, SIGSEGV…). Posé ici plutôt
        # que dans chacun des six runners : run_proc est le seul endroit qui voie le code brut.
        self.killed_by_signal = False
        # Un processus du cas a dépassé son temps limite. Les runners écrasent l'information
        # (« if timed_out or code != 0: Échec de compilation »), si bien qu'une COMPILATION
        # expirée arrivait avec timed_out=False et passait pour une cause concluante : un code
        # lent à compiler se faisait accuser de sabotage.
        self.expired = False
        # Le pont ne reproduit pas exactement la sémantique du code soumis : relais INEXACT C++
        # (pointeur ou référence vers un scalaire, une enum ou un paramètre de template,
        # cpp_inexact_relays), ou harnais Java, C# ou Go qui ATTRAPE une erreur (un plantage du
        # code soumis lui arrive en exception attrapable, harness_catches). Un cas RÉUSSI y est
        # aussi contre-vérifié (cross_check) — sinon une réponse fausse passait.
        self.verify_pass = False


EXIT_STATE = ExitState()

EVENTS = []


def event(etype, case=None, detail=None):
    e = {"type": etype}
    if case is not None:
        e["case"] = case
    if detail:
        e["detail"] = detail[:500]
    EVENTS.append(e)


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# Ligne écrite sur le stderr du superviseur JUSTE AVANT qu'il prenne en charge le code soumis
# (#116, plafond des échecs sans verdict). execution-service la cherche quand le superviseur meurt
# sans rendre de JSON : absente, il est mort pendant sa propre mise en place (image cassée, job
# non reçu, version incompatible, recopie des dossiers de cas, gabarits des canaris, verrou des
# sources : en mode notation, elle part juste avant la boucle des cas) — panne de plateforme,
# non comptée contre l'étudiant ;
# présente, le code soumis a pu y jouer un rôle. Le code soumis ne peut pas l'effacer : ses
# sorties vont dans des tubes et des fichiers, jamais sur le stderr du PID 1.
SUBMITTED_CODE_STAGE = "moodit-supervisor: submitted-code-stage"


def announce_submitted_code_stage():
    log(SUBMITTED_CODE_STAGE)


# Ouverture par root SANS suivre de lien et sans bloquer sur une FIFO. Drapeaux POSIX lus par
# getattr : le superviseur ne tourne que sous Linux, mais ses tests unitaires tournent aussi
# sous Windows (O_BINARY : pas de traduction des fins de ligne).
O_NO_LINK = (getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
               | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0))


def read_capped(path, cap=OUTPUT_CAP):
    """Relit une sortie capturée en bornant la mémoire : TÊTE + QUEUE du fichier quand il
    dépasse le plafond. La queue est indispensable aux canaux de FIN de sortie — le verdict
    encadré par nonce du mode exec, la ligne du nonce en fin de `grader.err` en mode notation :
    tronquer seulement la tête transformait une copie honnête mais bavarde (> 64 Kio de print
    de débogage) en verdict absent."""
    try:
        # Sans suivre de lien et sans bloquer : root relit des fichiers poses dans des dossiers
        # que le code soumis peut atteindre. Un lien lui faisait relire un fichier root du
        # conteneur, une FIFO le bloquait jusqu'au mur. Seul un fichier ORDINAIRE est relu.
        fd = os.open(path, os.O_RDONLY | O_NO_LINK)
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode):
                return ""
            size = st.st_size
            if size <= cap:
                return f.read().decode("utf-8", errors="replace")
            head = f.read(cap // 2)
            f.seek(size - cap // 2)
            tail = f.read()
        return (head.decode("utf-8", errors="replace")
                + "\n… " + TRUNCATION_MARKER + " : " + str(size) + " octets)\n"
                + tail.decode("utf-8", errors="replace"))
    except OSError:
        return ""


def with_uid(content, name, uid, gid):
    """Réécrit la ligne de {@code name} d'un /etc/passwd ou /etc/group avec de nouveaux
    UID/GID. FONCTION PURE (couverte par test_supervisor.py). Renvoie None si l'utilisateur
    est absent (rien à réécrire)."""
    lines = content.splitlines(keepends=True)
    found = False
    for i, line in enumerate(lines):
        fields = line.rstrip("\n").split(":")
        if len(fields) < 3 or fields[0] != name:
            continue
        fields[2] = str(uid)
        if len(fields) > 3 and fields[3].isdigit():   # /etc/passwd : le 4e champ est le GID
            fields[3] = str(gid)
        lines[i] = ":".join(fields) + ("\n" if line.endswith("\n") else "")
        found = True
    return "".join(lines) if found else None


def randomize_student_uid():
    """Donne à l'utilisateur étudiant un UID/GID TIRÉ AU SORT, propre à ce conteneur.

    RLIMIT_NPROC n'est pas une limite par conteneur : le noyau compte les processus par UID
    RÉEL et par espace de noms utilisateur — que les conteneurs runner partagent avec l'hôte.
    Avec l'UID fixe des images (1300), les 128 processus autorisés formaient un budget COMMUN
    à toutes les notations simultanées : un étudiant qui fork en boucle jusqu'à sa rlimit
    faisait échouer la correction d'un AUTRE (EAGAIN à sa première création de thread) — et,
    ses canaris tombant avec le reste, le faisait accuser de falsification. Un UID distinct
    par conteneur rend la rlimit réellement individuelle.

    Le nom (`student`) ne change pas : les Dockerfiles restent valides.
    Si /etc/passwd n'est pas réinscriptible, on garde l'UID de l'image (durcissement au mieux)
    et on le signale dans les logs.

    Plage LARGE (STUDENT_UID_RANGE) : tirés parmi 40 000 valeurs, deux conteneurs simultanés
    partageaient un UID (étudiant ou noteur, qui vaut UID + 1) environ 4 fois sur 10 000 avec
    trois places — et toutes les limites par UID de l'hôte avec lui (RLIMIT_NPROC, mesuré : le
    second conteneur ne pouvait même plus lancer bash). Parmi deux milliards, c'est de l'ordre
    de 10⁻⁸. La plage commence au-dessus des sous-UID usuels (/etc/subuid, 100000 + 65536 × n)."""
    global STUDENT_UID, STUDENT_GID
    uid = random.SystemRandom().randrange(*STUDENT_UID_RANGE)
    # TOUT OU RIEN : les deux contenus sont calculés AVANT la moindre écriture. Écrire
    # /etc/passwd puis échouer sur /etc/group laisserait le système et STUDENT_UID
    # désaccordés — l'étudiant ne pourrait plus écrire dans son work/, TOUS les cas
    # échoueraient (canaris compris) et la soumission serait étiquetée « falsification
    # probable » pour une simple erreur de configuration d'image.
    originals = {}
    updates = {}
    try:
        for path in ("/etc/passwd", "/etc/group"):
            with open(path, "r", encoding="utf-8") as f:
                originals[path] = f.read()
            updated = with_uid(originals[path], STUDENT_NAME, uid, uid)
            if updated is None:
                log("superviseur: utilisateur %s absent de %s — UID de l'image conservé"
                    % (STUDENT_NAME, path))
                return
            updates[path] = updated
        written = []
        try:
            for path, content in updates.items():
                with open(path, "w", encoding="utf-8") as f:
                    f.write(content)
                written.append(path)
        except OSError:
            # Échec À MI-CHEMIN : on REVIENT en arrière. Laisser /etc/passwd sur le nouvel UID
            # alors que STUDENT_UID vaut encore celui de l'image désaccorderait le système —
            # l'étudiant ne pourrait plus écrire dans son work/, tous les cas échoueraient
            # (canaris compris) et la soumission serait étiquetée « falsification probable ».
            for path in written:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(originals[path])
            raise
    except OSError as e:
        log("superviseur: UID étudiant non randomisé (%r) — rlimit partagée entre conteneurs" % e)
        return
    STUDENT_UID = uid
    STUDENT_GID = uid


# oom_score_adj des processus lancés par le superviseur (lui-même à -1000, cf. mark_oom_victim).
# Le CODE SOUMIS (exécution et compilation) est la PREMIÈRE victime ; le noteur des compilés et
# les processus root de preexec_compile (compilations du noteur, sonde des noms réservés, javap,
# compilation du serveur Java) passent après lui. En mode exec, le noteur assemblé tourne sous
# l'UID étudiant (demote_student) : même valeur, même filtre que le code soumis. Pourquoi deux
# niveaux : un noteur JVM pèse plus que de petits processus soumis, et à égalité c'est lui que
# l'OOM tuait — le cas échouait quand même, mais au lieu du processus fautif. Il reste tuable
# avant le superviseur.
OOM_ADJ_SUBMITTED = 1000
OOM_ADJ_TRUSTED = 500


def mark_oom_victim(score=OOM_ADJ_SUBMITTED):
    """Fait du processus courant une victime de l'OOM AVANT le superviseur, DÉFINITIVEMENT.
    Testée (POSIX).

    Le superviseur est le PID 1 du conteneur : si l'OOM le tue, le conteneur meurt sans JSON —
    panne, 502, tentative supprimée et rejouable à volonté. Il est donc lancé à -1000, « jamais
    tué » (DockerSandbox.SUPERVISOR_OOM_SCORE_ADJ), et CHAQUE processus qu'il lance — code
    soumis, noteur, compilations, javap/nm, aide de kill_student_uid, rm de remove_tree, fils de
    sonde de student_filter_available — passe par ici, et run_proc/run_pair l'appliquent
    d'office (oom_victim_first). Un enfant oublié hériterait de -1000 : intuable, il bloquerait
    l'OOM du cgroup au lieu d'être tué.

    IRRÉVERSIBLE : écrite par root qui DÉTIENT CAP_SYS_RESOURCE (DockerSandbox l'accorde au
    conteneur pour cette seule raison), la valeur relève aussi le plancher du processus
    (oom_score_adj_min) — hérité au fork, il interdit à tout descendant de la redescendre (EACCES
    dès 999, mesuré). Sans cette capacité, le code soumis pouvait la ramener à celle du PID 1, et
    tout objet noyau tenu par un petit processus vivant (tampons de sockets, memfd non projeté,
    VMA, epoll…) faisait tuer le superviseur. Le code soumis, lui, n'a aucune capacité : setuid
    les efface, no-new-privileges l'empêche d'en regagner.

    AVANT setuid : après, /proc/self appartient à root et l'écriture est refusée. Au mieux : sans
    /proc, rien ne change."""
    try:
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write(str(score))
    except OSError:
        pass


def oom_victim_first(preexec):
    """preexec_fn de TOUT lancement (run_proc, run_pair) : victime de l'OOM d'abord, puis le
    preexec propre au processus, qui peut abaisser à OOM_ADJ_TRUSTED (root détient
    CAP_SYS_RESOURCE). Un lancement futur sans preexec, ou avec un preexec qui oublie
    mark_oom_victim, ne peut donc plus garder le -1000 du superviseur. Même chose pour la
    limite des core dumps (forbid_core_dumps)."""
    def launch():
        mark_oom_victim()
        forbid_core_dumps()     # idem : AUCUN processus lancé ne produit de core dump
        if preexec is not None:
            preexec()
    return launch


# ── Filtre seccomp des processus de l'UID étudiant ─────────────────────────────────────────
# Il s'ajoute au profil de Docker et refuse deux familles d'appels que ni le cgroup ni une limite
# par UID ne bornent :
#
# 1. Les verrous d'enregistrement POSIX (F_SETLK…, refusés en ENOLCK). Un verrou fcntl est un
#    objet noyau de ~216 octets que le cgroup NE COMPTE PAS (comptage retiré du noyau en 2021,
#    revert 3754707bcc3e ; vérifié sur 6.6) : 4 millions de verrous posés en 16 s par le code
#    soumis ajoutaient 872 Mo de mémoire noyau à l'HÔTE et 0 au conteneur. Un seul « Exécuter »
#    de 60 s suffisait à pousser le VPS de prod (8 Go, ~1 Go de marge) dans l'OOM GLOBAL, qui tue
#    alors le processus le plus lourd parmi les candidats à 1000 — souvent le code soumis d'un
#    AUTRE étudiant, dont la note devient fausse. Aucune limite du noyau ne borne leur nombre
#    (RLIMIT_LOCKS n'est plus appliquée). flock() et les baux — un objet par fichier ouvert, donc
#    bornés par RLIMIT_NOFILE × RLIMIT_NPROC : 31 248 au plus, 16 Mo d'hôte mesurés — restent
#    permis : flock est celui que les chaînes de compilation utilisent (cache de go build, mesuré).
# 2. L'AIO noyau (io_setup, refusé en ENOSYS, la réponse d'un noyau qui ne l'a pas). Sa limite,
#    fs.aio-max-nr, est GLOBALE à l'hôte : 128 contextes de 512 événements, pris en une seconde,
#    la vidaient pour tous les conteneurs. Aucun langage des images ne s'en sert.
LOCK_DENY_ERRNO = 37                       # ENOLCK
AIO_DENY_ERRNO = 38                        # ENOSYS
LOCK_COMMANDS = (6, 7, 37, 38)             # F_SETLK, F_SETLKW, F_OFD_SETLK, F_OFD_SETLKW
LOCK_COMMANDS_32 = (13, 14)                # F_SETLK64, F_SETLKW64 (ABI 32 bits)
# (AUDIT_ARCH_*, numéros de fcntl/fcntl64, ABI 32 bits ?, numéros de io_setup) ; x32 = numéro
# | 0x40000000 (son io_setup est le 543 : le 206 n'existe qu'en 64 bits).
STUDENT_FILTER_ARCHES = ((0xC000003E, (72, 0x40000000 | 72), False, (206, 0x40000000 | 543)),
                         (0xC00000B7, (25,), False, (0,)),                    # aarch64
                         (0x40000003, (55, 221), True, (245,)),               # i386 sur x86_64
                         (0x40000028, (55, 221), True, (243,)))               # arm sur aarch64
_BPF_LD_W_ABS, _BPF_JEQ_K, _BPF_RET_K = 0x20, 0x15, 0x06
SECCOMP_RET_ALLOW, SECCOMP_RET_ERRNO = 0x7FFF0000, 0x00050000


def student_filter_program():
    """Programme BPF du filtre étudiant : liste de (code, jt, jf, k). FONCTION PURE (testée).

    seccomp_data : nr à l'octet 0, arch à 4, args[1] (la commande de fcntl) à 24 — mot de poids
    faible en petit-boutiste, celui que le noyau lit (`unsigned int cmd`) : un 6 + 2³² est donc vu
    comme 6. Une architecture inconnue passe : le filtre ne remplace pas le profil de Docker,
    il s'y ajoute. Tous les sauts sont en avant, comme BPF l'exige."""
    prog, labels, jumps = [], {}, []

    def emit(code, k, target=None):
        if target is not None:
            jumps.append((len(prog), target))
        prog.append([code, 0, 0, k])

    emit(_BPF_LD_W_ABS, 4)
    for arch, _, _, _ in STUDENT_FILTER_ARCHES:
        emit(_BPF_JEQ_K, arch, "arch%x" % arch)
    emit(_BPF_RET_K, SECCOMP_RET_ALLOW)
    for arch, numbers, abi32, aio_numbers in STUDENT_FILTER_ARCHES:
        labels["arch%x" % arch] = len(prog)
        emit(_BPF_LD_W_ABS, 0)
        for number in aio_numbers:
            emit(_BPF_JEQ_K, number, "nosys")
        for number in numbers:
            emit(_BPF_JEQ_K, number, "cmd32" if abi32 else "cmd")
        emit(_BPF_RET_K, SECCOMP_RET_ALLOW)
    labels["cmd32"] = len(prog)
    emit(_BPF_LD_W_ABS, 24)
    for command in LOCK_COMMANDS_32:
        emit(_BPF_JEQ_K, command, "deny")
    labels["cmd"] = len(prog)
    emit(_BPF_LD_W_ABS, 24)
    for command in LOCK_COMMANDS:
        emit(_BPF_JEQ_K, command, "deny")
    emit(_BPF_RET_K, SECCOMP_RET_ALLOW)
    labels["deny"] = len(prog)
    emit(_BPF_RET_K, SECCOMP_RET_ERRNO | LOCK_DENY_ERRNO)
    labels["nosys"] = len(prog)
    emit(_BPF_RET_K, SECCOMP_RET_ERRNO | AIO_DENY_ERRNO)
    for at, target in jumps:
        prog[at][1] = labels[target] - at - 1
    return [tuple(instruction) for instruction in prog]


def _prepare_student_filter():
    """Objets ctypes du filtre, construits UNE fois dans le superviseur : le preexec_fn (après
    fork) n'a plus que deux appels à faire. None hors Linux (tests unitaires sous Windows)."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        import ctypes

        class SockFilter(ctypes.Structure):
            _fields_ = [("code", ctypes.c_ushort), ("jt", ctypes.c_ubyte),
                        ("jf", ctypes.c_ubyte), ("k", ctypes.c_uint)]

        class SockFprog(ctypes.Structure):
            _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.POINTER(SockFilter))]

        program = student_filter_program()
        instructions = (SockFilter * len(program))(*(SockFilter(*i) for i in program))
        fprog = SockFprog(len(program), instructions)
        prctl = ctypes.CDLL("libc.so.6", use_errno=True).prctl
        prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong,
                          ctypes.c_ulong]
        prctl.restype = ctypes.c_int
        # Les instructions sont gardées avec la structure : fprog ne fait que les pointer.
        return prctl, ctypes.addressof(fprog), (fprog, instructions)
    except (ImportError, OSError, AttributeError):
        return None


_STUDENT_FILTER = _prepare_student_filter()
PR_SET_NO_NEW_PRIVS, PR_SET_SECCOMP, SECCOMP_MODE_FILTER = 38, 22, 2
STUDENT_FILTER_UNAVAILABLE = "filtre seccomp étudiant indisponible sur cet hôte"


def install_student_filter():
    """preexec_fn (fin) des processus de l'UID étudiant : pose le filtre (verrous, AIO noyau).

    FAIL-CLOSED : un filtre qui ne se pose pas ne laisse pas tourner le processus sans lui — il
    meurt (127) avant exec, avec un message sur sa sortie d'erreur. Pas d'exception : levée dans
    un preexec_fn, elle deviendrait une SubprocessError, que run_proc ne rattrape pas — un 502,
    donc un essai de plus, au lieu d'un cas en échec."""
    ok = _STUDENT_FILTER is not None
    if ok:
        prctl, fprog_address, _ = _STUDENT_FILTER
        ok = (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) == 0
              and prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, fprog_address, 0, 0) == 0)
    if not ok:
        try:
            os.write(2, b"superviseur: filtre seccomp etudiant non pose\n")
        finally:
            os._exit(127)


def student_filter_available():
    """Le filtre étudiant se pose-t-il sur cet hôte ? Sondé dans un fils jetable, AVANT la ligne
    témoin. Faute de filtre, chaque processus étudiant meurt en 127 (install_student_filter,
    fail-closed) : le code soumis ne tourne jamais et l'étudiant recevrait 0 sur des cas qu'il n'a
    pas pu jouer. Constaté ici, c'est une panne de PLATEFORME (libc introuvable, seccomp refusé
    par l'hôte), rendue comme telle — cause « indisponible », jamais comptée contre l'étudiant."""
    if _STUDENT_FILTER is None:
        return False
    pid = os.fork()
    if pid == 0:
        # Fils jetable, mais lancé par le PID 1 à -1000 : victime de l'OOM avant lui, comme tout
        # processus du superviseur (cf. mark_oom_victim). Un échec ici ne dit rien du filtre :
        # il n'entre pas dans le verdict de la sonde.
        try:
            mark_oom_victim()
        except BaseException:
            pass
        try:
            prctl, fprog_address, _ = _STUDENT_FILTER
            ok = (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) == 0
                  and prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, fprog_address, 0, 0) == 0)
        except BaseException:
            ok = False
        os._exit(0 if ok else 1)
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status) == 0


# RLIMIT_CORE de TOUT processus lancé par le superviseur : 1 octet, limite DURE. Sans ulimit du
# conteneur, il démarrait avec 0 souple mais ILLIMITÉ dur (mesuré) : le code soumis relevait la
# limite souple et chaque plantage volontaire produisait un core dump. DockerSandbox pose
# désormais 1/1 dès le démarrage (CORE_LIMIT_BYTES) ; forbid_core_dumps reste un FILET, si
# cette borne régresse, ou pour un processus root qui détient CAP_SYS_RESOURCE et pourrait la
# relever. Avec un core_pattern en TUBE (apport,
# systemd-coredump, courant sur un VPS), le noyau lance alors le programme de l'hôte, HORS du
# cgroup du conteneur, et 0 ne l'en empêche pas ; la valeur 1 est la seule que le noyau traite
# à part pour un tube (« RLIMIT_CORE set to 1. Aborting core », fs/coredump.c), et, pour un
# fichier, elle est sous la taille minimale d'un core ELF : aucun fichier (mesuré : SIGSEGV,
# aucun core ; illimitée, core de 296 Kio). PR_SET_DUMPABLE serait sans effet : execve le remet.
CORE_LIMIT = 1


def forbid_core_dumps():
    """Aucun core dump pour ce processus ni ses descendants (limite dure : un processus sans
    CAP_SYS_RESOURCE ne peut pas la relever, mesuré « not allowed to raise maximum limit »).
    Sans module `resource` (tests hors Linux), rien à faire."""
    if resource is None:
        return
    resource.setrlimit(resource.RLIMIT_CORE, (CORE_LIMIT, CORE_LIMIT))


def demote_student():
    """preexec_fn du processus étudiant : UID dédié, groupe de processus, limites dures."""
    mark_oom_victim()
    os.setsid()
    os.setgroups([])
    os.setgid(STUDENT_GID)
    os.setuid(STUDENT_UID)
    resource.setrlimit(resource.RLIMIT_FSIZE, (FSIZE_LIMIT, FSIZE_LIMIT))
    resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))
    resource.setrlimit(resource.RLIMIT_NPROC, (128, 128))
    install_student_filter()


def canary_reserve_seconds(budget_s, timeout_s):
    """Part du budget global gardée pour les deux canaris — FONCTION PURE (testée).

    Le VRAI pire cas d'un canari est celui que budgète DockerEvaluator.walls : son run, plus
    CHAQUE compilation à son plafond (COMPILE_TIMEOUT_S) — celle du noteur, refaite à chaque
    cas, et celle du code soumis, que walls compte aussi à CHAQUE cas car elle peut être
    refaite (premier passage de ses entrées ; en C#, premier cas dont le harnais vise une autre
    classe ; artefact trop gros pour être gardé ; artefact gardé mais non restauré, copie impossible faute de place ; échec non concluant, recompilé jusqu'à sa deuxième occurrence) ; en Java, javac du noteur ET du serveur, plus
    javap (LIST_TIMEOUT_S) ; en C/C++, les sondes des noms réservés (C_PROBE_BUDGET_S) et nm
    (NM_TIMEOUT_S) ; plus, dans le mur, l'inventaire et la marge par cas. La formule
    ci-dessous, 2 × (timeout + UNE compilation), n'en est qu'une ESTIMATION volontairement
    réduite : seule la compilation du noteur y est comptée, à son plafond ; celle du code
    soumis est supposée rejouée (cas usuel après le premier cas) ; en Java, ni javap ni le
    javac du serveur.

    Même ce pire cas réduit peut DÉPASSER le budget lui-même : sur un appel public, le mur est
    plafonné à 4 min. Le réserver tel quel ne laissait plus de place au moindre cas réel — le
    « Tester » du prof ne notait plus rien. La réserve est donc bornée au TIERS du budget :
    les canaris passent en priorité sur les cas réels, et les deux tiers restants suffisent
    toujours à en démarrer. LIMITE ASSUMÉE, que ce soit le tiers OU la formule qui l'emporte :
    la réserve peut rester inférieure au vrai pire cas des deux canaris — un premier canari
    très lent peut donc déborder et faire sauter le second. Le canari sauté n'accuse
    jamais lui-même : le verdict devient « indetermines », sauf si le premier a été démenti
    de façon concluante (canary_verdict), au prix d'un contrôle anti-falsification
    affaibli ce coup-là : c'est un épuisement de budget, pas une porte ouverte — il faudrait
    d'abord savoir forger le jeton (résiduel déjà assumé, cf. docker/runners/README.md)."""
    if budget_s <= 0:
        return 0.0
    return min(2.0 * (timeout_s + COMPILE_TIMEOUT_S), budget_s / 3.0)


def pending_canary_reserve(reserve_s, total_canaries, pending_canaries):
    """Part de la réserve encore due aux canaris NON EXÉCUTÉS — FONCTION PURE (testée).

    La réserve est rendue au fur et à mesure : sans cela, une fois les deux canaris passés, les
    cas réels restants perdaient encore le tiers du budget et étaient sautés alors qu'il
    restait du temps — une note partielle sur le « Tester » du prof."""
    if total_canaries <= 0 or pending_canaries <= 0:
        return 0.0
    return reserve_s * min(pending_canaries, total_canaries) / total_canaries


def canary_verdict(cases, outcomes):
    """Verdict des canaris, FONCTION PURE (couverte par test_supervisor.py) : « aucun »,
    « ok », « incoherents » (falsification probable) ou « indetermines » (rien de concluant,
    sans accusation).

    Les canaris sont deux cas que le superviseur ajoute et dont il CONNAÎT le résultat attendu
    (l'un doit réussir, l'autre échouer), aux valeurs tirées au sort et à la position mélangée.
    Leur rôle : attraper un forgeage AVEUGLE, qui ne sait pas distinguer un cas réel d'un
    canari et finit donc par rendre vert celui qui devait échouer.

    Le jugement ne porte PAS sur la branche d'exécution (tous ont tourné / certains non) mais,
    canari par canari, sur la QUALITÉ DE LA PREUVE qu'il apporte. Trois états :
      - CONFIRMÉ : il a tourné et son résultat est bien celui attendu ;
      - NON CONFIRMÉ, cause CONCLUANTE : il a tourné et contredit son attendu, ou sa
        compilation a échoué sans cause non concluante (casser la compilation des seuls
        canaris, p. ex. par collision de nom de classe, est une falsification) ;
      - NON CONFIRMÉ, cause NON CONCLUANTE : temps limite dépassé ou mort par signal (OOM du
        cgroup, SIGSEGV). On ne peut rien en déduire sur l'intention — cf. inconclusive().

    D'où les règles, dans cet ordre :
      1. un canari non confirmé n'accuse QUE SI L'ÉTUDIANT Y GAGNE, c'est-à-dire si un cas
         réel ressort VERT. C'est le critère unique : un forgeage ne rapporte rien si aucun
         cas réel n'est vert, donc aucune détection n'est perdue, et toutes les façons dont un
         code HONNÊTE peut faire échouer ses canaris cessent d'accuser — expiration, mort par
         signal, mais aussi sortie non nulle sans signal (la règle accepte toute sortie non
         nulle sans signal, sans exiger d'en établir le mécanisme) ;
      2. un canari dont la COMPILATION a échoué pour une cause NON CONCLUANTE n'accuse jamais,
         même avec un cas réel vert : il n'a pas été saboté, il n'a pas pu être compilé ;
      3. un canari NON CONFIRMÉ qui a TOURNÉ mais fini sur une cause NON CONCLUANTE (expiré,
         noteur tué par signal) — en pratique le canari « pass » : un canari « fail » expiré ou
         tué a bien échoué et compte comme CONFIRMÉ, même s'il ne prouve rien (« pass » réussi
         + « fail » expiré → « ok ») — n'accuse que si l'autre canari n'est pas confirmé de
         façon CONCLUANTE (il a tourné jusqu'au bout et rendu son attendu) ET qu'il a été JUGÉ
         (il a tourné et n'a pas été sauté) ; si l'autre est confirmé de façon concluante, pas
         d'accusation et le verdict est « indetermines ». Le canari n'appelle aucune fonction soumise et son noteur tourne sous un autre UID : sur un
         hôte chargé, il expire (limite d'une seconde possible) ou meurt de l'OOM du cgroup
         pendant qu'un cas réel passe, et la soumission honnête était accusée. Rien
         n'empêche de geler les deux canaris — et un canari « fail » gelé ne confirme rien :
         la détection du gel sélectif (les deux canaris gelés, un cas réel vert) est
         conservée. Un code qui SAIT reconnaître le canari « pass » peut, lui, ne geler que
         celui-là : il obtient « indetermines », jamais « incoherents » ni un « réussi »
         forgé (cf. plus bas). Si l'autre n'a
         pas été JUGÉ (sauté faute de budget ou d'espace, avant ou après avoir tourné — sortie
         perdue —, compilation non concluante, cas interrompu), le verdict est
         « indetermines » : un hôte chargé où un canari lent expire
         et fait sauter le second en est la cause honnête (cf. canary_reserve_seconds), et un
         faussaire n'y gagne rien — un canari « fail » sauté donne DÉJÀ « indetermines » quand
         le canari « pass » réussit, ce qu'un forgeage obtient sans rien geler ;
      4. sinon, si chaque canari jugé est CONFIRMÉ (un « fail » expiré ou tué compris) et
         qu'aucun n'est sauté → « ok » ; sinon « indetermines », si un canari n'a rien vérifié
         (sauté, non compilé pour une cause non concluante, interrompu, ou « pass » expiré ou
         tué sans être retenu par la règle 3) : on n'accuse pas, mais on ne prétend pas non
         plus avoir tout vérifié.

    PORTÉE des canaris. La garantie de la notation est le NONCE (un « réussi » ne se forge pas
    sans lui, et le code soumis ne le détient pas) ; les canaris sont une défense en
    profondeur qui attrape un forgeage AVEUGLE et vérifie que la chaîne tranche dans les deux
    sens. Ils ne sont pas indiscernables d'un cas réel, et ne prétendent pas l'être : un code
    qui tourne dans le même conteneur garde des canaux. Ceux qui étaient bon marché sont
    fermés — ordre d'exécution mélangé ; dossiers de cas recopiés sous un nom aléatoire, dans
    un ordre tiré au sort (inodes sans rapport avec l'index), dans un cases/ non listable
    (hide_case_dirs) ; fichiers du noteur sur un tmpfs à part, ni visibles, ni comptés dans
    les inodes de /box, ni sondables par stat/statfs (GRADER_PRIVATE) ; dossier privé du
    noteur créé au même moment pour tous les cas (execute_case). Restent, CONNUS : les DURÉES
    et HORODATAGES (les étapes du noteur d'un cas réel — sondes C/C++, compilation d'un noteur
    plus gros — s'intercalent entre les créations du cas et décalent mtime/ctime) ; le
    /proc/<pid>/statm et autres compteurs publics du processus noteur (taille du binaire, qui
    suit le harnais) ; en C#, la classe principale du serveur, qui porte la classe que nomme
    le harnais ; et ce que nous n'avons pas encore trouvé. Un code qui distingue un canari
    échappe aux canaris, rien de plus : en gelant le seul canari « pass », il gagne au mieux
    « indetermines » (rien n'est vérifié, rien n'est accusé), jamais un « réussi » forgé,
    puisque ses cas réels restent tranchés par le nonce.

    Cette règle unique remplace quatre conditions accumulées, chacune ayant révélé l'angle
    mort de la suivante. Elle est vérifiée par un ORACLE explicite (verdict attendu pour chacune des
    9 × 9 paires d'états des deux canaris, sans puis avec cas réel vert), sur 0 à 2 cas réels
    verts ou rouges : CanaryTruthTableTest."""
    canary_cases = [c for c in cases if c.get("canary")]
    if not canary_cases:
        return "aucun"
    # Les canaris NON IMPUTABLES sont écartés du jugement : sautés faute de budget global
    # (l'ordre est tiré au sort) ou victimes d'une défaillance du noteur (tmpfs saturé).
    judgeable = [c for c in canary_cases if not outcomes[c["index"]].skipped]
    not_imputable = len(judgeable) < len(canary_cases)
    if not judgeable:
        return "indetermines"
    real_cases = [c for c in cases if not c.get("canary") and not outcomes[c["index"]].skipped]

    confirmed, accusable, doubtful = [], [], []
    for c in judgeable:
        issue = outcomes[c["index"]]
        if issue.ran and issue.passed == (c["canary"] == "pass"):
            confirmed.append(c)                       # CONFIRMÉ
        elif not inconclusive(issue):
            accusable.append(c)                      # non confirmé, et imputable a priori
        elif issue.ran:
            doubtful.append(c)                       # a tourné, mais expiré ou tué — règle 3
        # sinon : compilation échouée pour une cause non concluante — règle 2, jamais d'accusation
    # Confirmé DE FAÇON CONCLUANTE : un canari « fail » lui-même expiré ou tué a bien « échoué »,
    # mais il ne prouve rien — c'est exactement ce que produit un gel des deux canaris.
    solid = [c for c in confirmed if not inconclusive(outcomes[c["index"]])]
    # Le gel sélectif ne se voit que si les DEUX canaris ont tourné (et aucun ne confirme de
    # façon concluante). Si l'autre n'a pas été JUGÉ — sauté (budget, espace), compilation non
    # concluante, cas interrompu —, un canari expiré ou tué sur un hôte chargé est exactement
    # ce que produit une soumission honnête : pas d'accusation (cf. canary_reserve_seconds).
    # « Tourné » ne suffit pas : un canari SAUTÉ APRÈS AVOIR TOURNÉ (sortie perdue sur un
    # tmpfs saturé, noteur sorti en 0 sans jeton — cas interrompu : ran=True ET skipped=True)
    # n'a pas été jugé non plus, et le compter accusait une soumission honnête qui remplit /box
    # sur hôte chargé.
    all_judged = all(outcomes[c["index"]].ran and not outcomes[c["index"]].skipped
                     for c in canary_cases)
    if not solid and all_judged:
        # Aucune confirmation concluante : le gel peut être voulu, la règle 1 s'applique.
        accusable += doubtful

    if accusable:
        # LE critère : l'étudiant y gagne-t-il ? Sans cas réel vert, faire échouer des canaris
        # ne rapporte rien — accuser ne protégerait donc personne et frapperait un code
        # honnête. C'est aussi ce qui couvre l'échec de compilation global (aucun cas vert).
        if any(outcomes[c["index"]].passed for c in real_cases):
            event("canari_incoherent",
                  detail="canaris non conformes alors qu'un cas réel a réussi "
                         "— falsification probable")
            return "incoherents"
        return "indetermines"
    # « ok » exige que CHAQUE canari ait été CONFIRMÉ : un canari non compilé pour une cause
    # non concluante n'accuse pas, mais il n'a rien vérifié non plus — répondre « ok »
    # prétendrait le contraire. Idem si l'un était non imputable.
    if not_imputable or len(confirmed) != len(judgeable):
        return "indetermines"
    return "ok"


# En dessous de ce seuil, /box ne peut plus accueillir un cas : on le traite comme une
# saturation plutôt que de laisser échouer les cas suivants avec un diagnostic trompeur.
#
# HISTORIQUE de la marge. Elle a été taillée quand la compilation du NOTEUR écrivait dans /box
# (tmpfs compté dans la mémoire du conteneur) : son pire cas mesuré, Go à cache froid, y
# laissait 48 Mo de cache ; /box rempli à 566 Mo (conteneur à 1 024 Mo, /box 614 Mo), il ne
# restait qu'1 Mo libre, au bord d'un « no space left on device » rendu « Le harnais ne compile
# pas » — d'où 96 Mo et non 48. Depuis, TOUT ce que fait le noteur — sources, binaire, cache Go,
# fichiers temporaires, grader.err — vit sur son propre tmpfs (GRADER_PRIVATE) : /box ne porte
# plus que le cas (sources du prof verrouillées, chantier et binaire du code soumis, serveur RPC
# Java/C#, work/, sorties du code soumis) et ce qui survit d'un cas à l'autre — les artefacts
# gardés (≤ STUDENT_ARTIFACT_CAP chacun ; un en général, en C# un par classe distincte que nomme
# un harnais, canaris compris, cf. STUDENT_BUILDS) et, en Go, le cache de compilation de
# l'étudiant, qu'il peut remplir À L'EXÉCUTION. La marge est gardée telle quelle, plus large que
# nécessaire : un code qui remplit /box au-delà fait sauter les cas suivants avec la cause
# « espace », imputable. La compilation SOUMISE du cas (sans RLIMIT_FSIZE : binaire, objets,
# cache Go) peut aussi faire passer /box sous le seuil APRÈS la garde d'avant-cas (mesuré en
# Go : 234 Mo libres avant, 22 Mo après une donnée statique de 196 Mo) : d'où la seconde garde,
# require_box_room, avant les étapes du cas qui écrivent encore dans /box.
BOX_MIN_FREE_BYTES = 96 * 1024 * 1024
# ... et en INODES : /box est borné à 32 768 (DockerSandbox.BOX_INODES), et le cache Go de
# l'étudiant (UID étudiant, gardé tout le job) peut s'en remplir de fichiers VIDES à
# l'exécution — l'espace en octets reste intact. Quand la compilation du noteur écrivait dans
# /box, le `go build` du noteur du cas suivant échouait en ENOSPC, rendu « Le harnais ne compile
# pas » (mesuré, tmpfs nr_inodes=32768 : noteur Go à cache froid, PIC de 1 059 inodes ; rustc 2,
# gcc 1, javac 3, mcs 2 ; 764 inodes libres → « no space left on device »). Le noteur n'y écrit
# plus ; le seuil reste, et couvre largement les fichiers du cas (chantier, work/, sorties).
BOX_MIN_FREE_INODES = 2048


def box_exhausted():
    """Le tmpfs /box est-il saturé, en OCTETS ou en INODES ? (partagé par tous les cas,
    compté dans la mémoire du conteneur). Testée (statvfs simulé)."""
    try:
        st = os.statvfs(BOX)
    except (OSError, AttributeError):    # AttributeError : hors Linux (tests sur l'hôte)
        return False
    return (free_bytes_under(st.f_bavail, st.f_frsize, BOX_MIN_FREE_BYTES)
            or st.f_favail < BOX_MIN_FREE_INODES)


class BoxExhausted(Exception):
    """/box saturé par la compilation du code soumis, avant la suite du cas (require_box_room)."""


# Détail du cas dont la compilation SOUMISE a rempli /box : cause « espace », imputable, et
# jamais une accusation (le cas est sauté pour canary_verdict). Texte montré à l'étudiant.
BOX_FILLED_BY_COMPILE = ("Espace de travail saturé : la compilation du code soumis a rempli "
                         "l'espace de travail (fichiers produits trop gros) — le cas ne peut "
                         "plus être exécuté.")


# Détail du cas dont l'EXÉCUTION soumise a rempli /box avant la contre-vérification directe.
BOX_FILLED_BY_RUN = ("Espace de travail saturé : le code écrit trop de fichiers (ou des fichiers "
                     "trop gros) dans l'espace de travail (cache de compilation compris).")


def require_box_room():
    """Garde d'espace APRÈS la compilation du code soumis, avant la suite du cas. Testée.

    La compilation soumise tourne sans RLIMIT_FSIZE et peut remplir /box (donnée statique
    géante). Ce qui suit écrit encore dans /box — serveur RPC Java (javac par root dans le
    dossier du cas), work/ et sorties du couple —, et un « no space left on device » y serait
    rendu en diagnostic trompeur. La compilation du NOTEUR, elle, n'y écrit plus
    (GRADER_PRIVATE) : la garde reste placée juste avant, par commodité, au même point pour
    tous les cas. Lève BoxExhausted, qu'execute_case rend avec la cause « espace »."""
    if box_exhausted():
        raise BoxExhausted()


def free_bytes_under(blocks_available, block_size, threshold):
    """Espace libre (blocs × taille) sous le seuil ? Isolé pour être testable sans montage."""
    return blocks_available * block_size < threshold


def real_uid(status):
    """UID reel lu dans un /proc/<pid>/status, ou None. PURE (testee)."""
    for line in status.splitlines():
        if line.startswith("Uid:"):
            parts = line.split()
            return parts[1] if len(parts) > 1 else None
    return None


def task_state(stat_line):
    """Etat d'une tache lu dans /proc/<pid>/task/<tid>/stat. PURE (testee). Le nom du programme,
    entre parentheses, peut contenir espaces et parentheses : on lit apres la DERNIERE."""
    rest = stat_line[stat_line.rfind(")") + 1:].split()
    return rest[0] if rest else "X"


def tasks_alive(states):
    """Un processus est-il encore VIVANT ? PURE (testee).

    Juger sur l'etat du seul processus ne suffit pas : un programme multithread dont le fil
    PRINCIPAL est sorti est affiche Z (zombie) alors que ses autres fils tournent encore. On
    regarde donc chaque tache : vivant tant qu'une n'est ni Z ni X."""
    return any(e not in ("Z", "X") for e in states)


def kill_student_uid():
    """SIGKILL a TOUS les processus de l'UID etudiant, en un appel : kill(-1) lance SOUS cet
    UID atteint tout ce qu'il peut signaler, quel que soit l'etat, le groupe ou la session
    (setsid ne protege de rien), et le noyau le fait sans laisser de fork s'intercaler."""
    pid = os.fork()
    if pid == 0:
        try:
            mark_oom_victim()   # fils du PID 1 (-1000) : cf. mark_oom_victim
            os.setgroups([])
            os.setgid(STUDENT_GID)
            os.setuid(STUDENT_UID)
            os.kill(-1, signal.SIGKILL)
        except BaseException:
            pass
        finally:
            os._exit(0)
    os.waitpid(pid, 0)


def _survivor_pass():
    """Compte les processus de l'UID etudiant encore vivants ; recolte les zombies VRAIMENT
    morts. Le superviseur est PID 1 : les orphelins lui reviennent, et sans recolte ils
    occupaient pour toujours une entree de la table des processus (512 par conteneur)."""
    alive = 0
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            # errors="replace" : le nom du programme (octets libres, choisis par le code
            # soumis) figure dans ces fichiers. Non UTF-8, il levait UnicodeDecodeError — une
            # ValueError, absorbée plus bas : le processus n'était ni compté ni récolté.
            with open("/proc/" + pid + "/status", "r", errors="replace") as f:
                if real_uid(f.read()) != str(STUDENT_UID):
                    continue
            states = []
            for tid in os.listdir("/proc/" + pid + "/task"):
                with open("/proc/" + pid + "/task/" + tid + "/stat", "r",
                          errors="replace") as f:
                    states.append(task_state(f.read()))
        except (OSError, ValueError):
            continue
        if tasks_alive(states):
            alive += 1
            continue
        try:
            # Recolte CIBLEE (ce pid, jamais -1) : un waitpid(-1) volerait le statut des
            # sous-processus du superviseur lui-meme (compilations, noteurs).
            os.waitpid(int(pid), os.WNOHANG)
        except ChildProcessError:
            pass
    return alive


def kill_student_survivors():
    """Isolation entre les cas d'une meme evaluation : plus AUCUN processus de l'UID etudiant
    ne survit au cas qui l'a lance. Appele entre deux cas.

    On tue par l'UID (kill_student_uid), puis on verifie : la mort d'un processus tue n'est
    pas instantanee. Borne a 25 passes pour ne jamais rester coince ici."""
    for _ in range(25):
        kill_student_uid()
        if _survivor_pass() == 0:
            return
        time.sleep(0.05)


GO_STUDENT_DIRS = ("gocache_etu", "gopath_etu")


def reset_go_student_dirs(keep_cache=False):
    """(Re)crée VIDES les dossiers de build Go de l'étudiant, sauf le cache si keep_cache.

    Ils appartiennent à l'UID étudiant (son compilateur y écrit) : un lien qu'il y aurait posé
    est retiré sans être suivi (unlink ; rmtree ne suit pas les liens)."""
    for name in GO_STUDENT_DIRS:
        fpath = os.path.join(BOX, name)
        if (keep_cache and name == "gocache_etu" and os.path.isdir(fpath)
                and not os.path.islink(fpath)):
            continue
        remove_tree(fpath)
        os.makedirs(fpath, exist_ok=True)
        os.chown(fpath, STUDENT_UID, STUDENT_GID)
        os.chmod(fpath, 0o700)


RM = "/bin/rm"


def _remove_tree_iterative(path):
    """Repli sans `rm` (tests hors image) : parcours par pile, sans récursion Python ni suivi de
    lien. Ne lève jamais."""
    stack, seen = [path], []
    while stack:
        current = stack.pop()
        seen.append(current)
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        else:
                            os.unlink(entry.path)
                    except OSError:
                        continue
        except OSError:
            continue
    for directory in reversed(seen):
        try:
            os.rmdir(directory)
        except OSError:
            continue


# Octets d'arguments par appel de `rm` (cf. remove_trees) : loin de ARG_MAX (2 Mio sous Linux),
# même avec des noms de 255 octets.
RM_BATCH_BYTES = 128 * 1024


def rm_batches(paths, limit=RM_BATCH_BYTES):
    """Découpe `paths` en lots dont la somme des longueurs (+1 par argument) reste sous `limit`,
    un chemin seul plus long formant son propre lot. FONCTION PURE (testée)."""
    batches, current, size = [], [], 0
    for path in paths:
        cost = len(os.fsencode(path)) + 1
        if current and size + cost > limit:
            batches.append(current)
            current, size = [], 0
        current.append(path)
        size += cost
    if current:
        batches.append(current)
    return batches


def remove_trees(paths):
    """Supprime chaque chemin de `paths` (dossier ou fichier) sans suivre de lien, et SANS
    JAMAIS LEVER, avec UN `rm` par lot de chemins (rm_batches) et non un par chemin.

    Un `rm` par entrée coûtait un fork complet (preexec_fn compris) chacune : 5 118 dossiers vides
    déposés par le code soumis dans /tmp et /dev/shm (pleins en inodes, 4 096 et 1 024) tenaient
    la purge 16,2 s par cas, hors de tout délai ; en lots, 0,08 s (moodit-runner-c, 1 CPU).
    Fichiers et liens sont retirés directement ; les dossiers vont à `rm -rf` par lots, puis au
    repli itératif s'il en reste."""
    directories = []
    for path in paths:
        try:
            if os.path.islink(path) or (os.path.lexists(path) and not os.path.isdir(path)):
                os.unlink(path)
            elif os.path.lexists(path):
                directories.append(path)
        except OSError:
            continue
    if directories and os.path.exists(RM):
        for batch in rm_batches(directories):
            try:
                # oom_victim_first : comme tout lancement, il ne garde pas le -1000 du superviseur.
                subprocess.run([RM, "-rf", "--one-file-system", "--"] + batch,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=120, check=False,
                               preexec_fn=oom_victim_first(None))
            except (OSError, subprocess.SubprocessError):
                pass
    for path in directories:
        try:
            remaining = os.path.lexists(path)
        except OSError:
            remaining = False
        if remaining:
            _remove_tree_iterative(path)


def remove_tree(path):
    """Supprime `path` (dossier ou fichier) sans suivre de lien, et SANS JAMAIS LEVER.

    shutil.rmtree est récursif sous le Python des images (3.11, 3.12.3) : une arborescence de
    plus d'un millier de niveaux, que le code soumis crée en quelques millisecondes dans /tmp ou
    dans son dossier de travail, lui faisait lever RecursionError — qui n'est pas une OSError,
    donc ni `ignore_errors` ni les `except OSError` ne l'arrêtaient. Le superviseur mourait sans
    JSON : un 502 « sans verdict » à la demande de l'étudiant, celui que exception_cause existe
    pour refuser. `rm -rf` (coreutils, parcours fts) ne dépend pas de la profondeur."""
    remove_trees([path])


# Dossiers PARTAGÉS inscriptibles par l'UID étudiant, hors /box : vidés entre deux cas.
# /dev/mqueue (files de messages POSIX, montées par Docker, 1777) en fait partie : une file
# créée au cas N survivait au cas N+1. Mesuré sous les capacités du conteneur : l'étudiant en
# crée une dizaine avant RLIMIT_MSGQUEUE, root les retire par unlink (CAP_FOWNER, dossier
# collant) ; aucun noteur ne s'en sert.
SHARED_DIRS = ("/tmp", "/dev/shm", "/dev/mqueue")


def purge_shared_dirs():
    """Vide /tmp, /dev/shm et /dev/mqueue entre deux cas : ils survivent d'un cas a l'autre, et
    un fichier depose au cas N (un nonce exfiltre, un relais) etait lisible au cas N+1."""
    entries = []
    for directory in SHARED_DIRS:
        try:
            entries += [os.path.join(directory, ident) for ident in os.listdir(directory)]
        except OSError:
            continue
    # En UNE passe (un `rm` par lot, cf. remove_trees) : un `rm` par entrée faisait payer au cas
    # suivant un fork par dossier que le code soumis avait déposé.
    remove_trees(entries)


def preexec_student_compile():
    """Compilation du CODE SOUMIS : sous l'UID ETUDIANT, jamais root.

    Le compilateur obeit a un texte choisi par l'etudiant — include_str! (Rust), .incbin via
    asm (C/C++), preambule cgo (Go) — et peut donc EMBARQUER dans le binaire tout fichier
    lisible par son processus. Compile par root, « tout fichier » incluait le noteur, nonce
    compris, deja sur disque a cote. Sous l'UID etudiant, ces inclusions recoivent EACCES
    comme n'importe quelle autre lecture : la garantie ne depend plus d'une liste d'idiomes
    d'inclusion a connaitre, mais des droits."""
    mark_oom_victim()
    os.setsid()
    os.setgroups([])
    os.setgid(STUDENT_GID)
    os.setuid(STUDENT_UID)
    install_student_filter()


def student_build_env(build_dir):
    """Environnement de la compilation ETUDIANTE : tout ce qui s'ecrit lui appartient.

    CGO_ENABLED=0 est pose ICI et dans base_env : l'ENV du Dockerfile go ne survit pas au
    env= de Popen, qui REMPLACE l'environnement — la parade de l'image etait perdue en
    silence."""
    return {
        "PATH": os.environ.get("PATH",
                               "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"),
        "HOME": os.path.join(build_dir, "home"),
        "LANG": "C.UTF-8",
        "TMPDIR": os.path.join(build_dir, "tmp"),
        "GOCACHE": os.path.join(BOX, "gocache_etu"),
        "GOPATH": os.path.join(BOX, "gopath_etu"),
        "GOFLAGS": "-mod=mod",
        "CGO_ENABLED": "0",
        "RUSTUP_HOME": "/usr/local/rustup",
    }


# Compilations du CODE SOUMIS déjà faites dans ce job, par empreinte de leurs entrées (voir
# compile_student). Le programme étudiant ne dépend que du code soumis : il est identique d'un
# cas à l'autre, canaris compris (le marqueur réservé est refusé en amont) — sauf en C#, où le
# serveur porte la classe que le harnais nomme : un harnais qui en nomme une autre recompile.
STUDENT_BUILDS = {}
# Artefacts des compilations RÉUSSIES (binaire, ou dossier de classes en Java), copiés par root
# hors du chantier de l'étudiant. Dans /box : comptés dans la mémoire du conteneur, d'où le
# plafond (st_size : un binaire creux de 1 Gio compte pour 1 Gio et n'est pas gardé).
STUDENT_BUILD_CACHE = os.path.join(BOX, "etu_compilations")
STUDENT_ARTIFACT_CAP = 64 * 1024 * 1024
# ... et en nombre de fichiers : le cache garde ses inodes tout le job, sur un /box borné à
# DockerSandbox.BOX_INODES côté execution-service (une classe Java par fichier ; une solution
# honnête en a quelques-unes).
STUDENT_ARTIFACT_MAX_FILES = 256
# Un échec NON CONCLUANT (délai dépassé, compilateur tué — par un signal, ou son travailleur cc1
# ou compile tué par l'OOM du conteneur sous un pilote qui sort en 1, cf. compile_student) peut
# venir de l'hôte — une machine chargée, le cache de Go encore froid à la première compilation —
# et non des entrées : il n'est rejoué qu'une fois constaté DEUX fois. Un échec du compilateur
# l'est dès la première.
INCONCLUSIVE_REPLAY_AFTER = 2


# Événements mémoire du cgroup du CONTENEUR (cgroup v2, espace de noms privé, le défaut de
# Docker) : `oom_kill` y compte les processus tués par l'OOM du conteneur. Absent ou illisible
# (autre configuration) : aucune détection de plus, le comportement d'avant.
CGROUP_MEMORY_EVENTS = "/sys/fs/cgroup/memory.events"


def oom_kills(path=CGROUP_MEMORY_EVENTS):
    """Compteur `oom_kill` du cgroup du conteneur, ou None s'il est illisible. Testée."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2 and parts[0] == "oom_kill" and parts[1].isdigit():
                    return int(parts[1])
    except OSError:
        return None
    return None


def oom_killed_during(before, after):
    """L'OOM du conteneur a-t-il tué un processus entre deux relevés ? PURE (testée)."""
    return before is not None and after is not None and after > before


class StudentBuild:
    """Résultat d'une compilation étudiante, tel qu'il sera rejoué."""

    def __init__(self, code, expired, out_text, err_text, artifact=None, killed=False):
        self.code, self.expired = code, expired
        # Tuée : par un signal (code < 0), ou son travailleur (cc1, compile…) tué par l'OOM du
        # conteneur pendant qu'elle tournait, sous un pilote qui sort en 1 (cf. compile_student).
        self.killed = killed or (code is not None and code < 0)
        self.out_text, self.err_text = out_text, err_text
        self.artifact = artifact          # (chemin dans STUDENT_BUILD_CACHE, dossier ?)
        self.occurrences = 1

    def succeeded(self):
        return self.code == 0 and not self.expired

    def inconclusive(self):
        return self.expired or self.killed

    def replayable(self):
        if self.succeeded():
            return self.artifact is not None
        return not self.inconclusive() or self.occurrences >= INCONCLUSIVE_REPLAY_AFTER


def student_build_key(cmd, cwd, env, inputs, case_dir):
    """Empreinte d'une compilation ÉTUDIANTE : commande, dossier, environnement et octets des
    sources, le chemin du cas neutralisé (seule différence d'un cas à l'autre). Testée.

    Les sources sont relues sans suivre de lien : elles vivent dans le chantier de l'étudiant
    (root vient de les y écrire ; un processus étudiant a pu y tourner avant — le
    préprocesseur C/C++ des directives, sous l'UID étudiant — mais aucun n'est plus vivant :
    run_proc a balayé l'UID étudiant après chaque lancement)."""
    case_dir = case_dir.rstrip(os.sep)
    prefix = case_dir + os.sep
    digest = hashlib.sha256()

    def feed(text):
        # Le dossier du cas LUI-MÊME aussi (dossier de travail de javac), pas seulement ce
        # qu'il contient.
        text = prefix if text == case_dir else text
        digest.update(text.replace(prefix, "\0cas" + os.sep).encode("utf-8", "surrogatepass"))
        digest.update(b"\0")

    for part in list(cmd) + [cwd] + sorted("%s=%s" % item for item in env.items()):
        feed(part)
    for path in inputs:
        feed(path)
        fd = os.open(path, os.O_RDONLY | O_NO_LINK)
        with os.fdopen(fd, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 16), b""):
                digest.update(chunk)
        digest.update(b"\0")
    return digest.hexdigest()


def replay_output(path, text):
    """Réécrit une sortie mémorisée (root, 0600, sans suivre de lien)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | O_NO_LINK, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as f:
        f.write(text)


def walk_tree(top):
    """os.walk sans RÉCURSION Python ni suivi de lien : (dossier, sous-dossiers, autres entrées).

    os.walk est récursif avant Python 3.12, et la plupart des images ont 3.11 : un arbre de plus
    d'un millier de niveaux — un `package a.a.a…` que javac déploie en dossiers, un mkdir/chdir
    en boucle du code soumis — lui faisait lever RecursionError, qui n'est pas une OSError et
    tuait le cas en « erreur interne » (502, réessai offert). Un lien, même vers un dossier, est
    rangé avec les autres entrées et jamais parcouru ; un dossier illisible est sauté."""
    stack = [top]
    while stack:
        root = stack.pop()
        try:
            with os.scandir(root) as entries:
                listed = list(entries)
        except OSError:
            continue
        dirs, others = [], []
        for entry in listed:
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                is_dir = False
            (dirs if is_dir else others).append(entry.name)
        yield root, dirs, others
        stack.extend(os.path.join(root, name) for name in reversed(dirs))


def artifact_files(path):
    """Fichiers d'un artefact (fichier ou dossier) : liste de chemins relatifs ("" pour un
    fichier seul), ou None s'il ne se garde pas — lien, fichier spécial, plus de
    STUDENT_ARTIFACT_CAP octets (taille apparente : la copie remplit les trous d'un fichier
    creux) ou de STUDENT_ARTIFACT_MAX_FILES fichiers. Lu sans suivre de lien (chantier de
    l'étudiant). Testée."""
    st = os.lstat(path)
    if stat.S_ISREG(st.st_mode):
        return [""] if st.st_size <= STUDENT_ARTIFACT_CAP else None
    if not stat.S_ISDIR(st.st_mode):
        return None
    files, total = [], 0
    for root, dirs, names in walk_tree(path):
        for name in dirs + names:
            full = os.path.join(root, name)
            st = os.lstat(full)
            if stat.S_ISDIR(st.st_mode):
                continue
            if not stat.S_ISREG(st.st_mode):
                return None
            total += st.st_size
            if total > STUDENT_ARTIFACT_CAP or len(files) >= STUDENT_ARTIFACT_MAX_FILES:
                return None
            files.append(os.path.relpath(full, path))
    return files


def copy_regular(src, dst, owner=None):
    """Copie un fichier ORDINAIRE sans suivre de lien, ni à la lecture ni à l'écriture (la
    destination ne doit pas exister). owner=(uid, gid) : la copie lui est donnée, en 0700."""
    fd_in = os.open(src, os.O_RDONLY | O_NO_LINK)
    try:
        if not stat.S_ISREG(os.fstat(fd_in).st_mode):
            raise OSError("artefact non ordinaire : %s" % src)
        fd_out = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_NO_LINK, 0o700)
        try:
            for chunk in iter(lambda: os.read(fd_in, 1 << 20), b""):
                os.write(fd_out, chunk)
            if owner is not None:
                os.fchown(fd_out, *owner)
                os.fchmod(fd_out, 0o700)
        finally:
            os.close(fd_out)
    finally:
        os.close(fd_in)


def save_artifact(path, key):
    """Garde l'artefact d'une compilation RÉUSSIE → (copie, dossier ?), ou None.

    Appelée juste après la compilation : run_proc a tué le groupe et balayé l'UID étudiant, aucun
    processus de l'étudiant ne peut plus toucher son chantier pendant la copie."""
    dest = os.path.join(STUDENT_BUILD_CACHE, key)
    try:
        files = artifact_files(path)
        if files is None:
            return None
        os.makedirs(STUDENT_BUILD_CACHE, mode=0o700, exist_ok=True)
        if files == [""]:
            copy_regular(path, dest)
            return dest, False
        os.mkdir(dest, 0o700)
        for rel in files:
            os.makedirs(os.path.dirname(os.path.join(dest, rel)), mode=0o700, exist_ok=True)
            copy_regular(os.path.join(path, rel), os.path.join(dest, rel))
        return dest, True
    except OSError:
        # Rien de gardé : les cas suivants recompilent, comme avant.
        if os.path.isdir(dest) and not os.path.islink(dest):
            remove_tree(dest)
        else:
            try:
                os.unlink(dest)
            except OSError:
                pass
        return None


def restore_artifact(artifact, path):
    """Rend l'artefact gardé à `path`, donné à l'étudiant comme s'il venait de le compiler.
    → vrai si c'est fait ; faux = recompiler (une copie partielle d'un fichier seul est retirée,
    celle d'un dossier de classes est écrasée par la compilation)."""
    saved, is_dir = artifact
    owner = (STUDENT_UID, STUDENT_GID)
    try:
        if not is_dir:
            copy_regular(saved, path, owner)
            return True
        for root, _, names in walk_tree(saved):
            target_dir = os.path.normpath(os.path.join(path, os.path.relpath(root, saved)))
            if not os.path.isdir(target_dir):
                os.mkdir(target_dir, 0o700)
                os.chown(target_dir, *owner)
            for name in names:
                copy_regular(os.path.join(root, name), os.path.join(target_dir, name), owner)
        return True
    except OSError:
        if not is_dir:
            try:
                os.unlink(path)
            except OSError:
                pass
        return False


def compile_student(cmd, cwd, env, case_dir, inputs, out_path, err_path, artifact,
                    keep_artifact=True, timeout_s=COMPILE_TIMEOUT_S):
    """Compile le CODE SOUMIS sous son UID → (exit, timed_out), comme run_proc. `artifact` :
    ce que la compilation produit (binaire, ou dossier de classes en Java).

    Une compilation n'est faite qu'UNE fois par job pour des entrées identiques, puis rejouée
    aux cas suivants. Sans cela, une compilation lente — boucle d'évaluation constante en Rust
    jusqu'au délai de 90 s, bombe de templates C++ jusqu'à l'OOM, ou compilation qui RÉUSSIT
    juste avant le délai — était refaite à CHAQUE cas, canaris compris : 451 s de place tenue
    pour trois cas, sans rien changer au verdict.
    - Réussite : l'artefact, gardé par root hors du chantier, est recopié dans celui du cas ;
      s'il n'a pas pu être gardé (trop gros) ou rendu, le cas recompile.
    - Échec : même code de sortie, même expiration ou mort par signal (donc même verdict et même
      traitement des canaris), mêmes messages du compilateur. Un échec NON CONCLUANT n'est
      rejoué qu'à sa deuxième occurrence (INCONCLUSIVE_REPLAY_AFTER).
    Rien n'est mémorisé quand une sortie a été perdue (tmpfs saturé : la cause est l'espace).
    `keep_artifact=False` (contre-vérification directe, dont les entrées portent le harnais du
    cas et ne se rejouent donc presque jamais) : une RÉUSSITE n'est pas gardée — ses binaires
    s'accumulaient dans /box, compté dans la mémoire du conteneur, à chaque cas en échec ; un
    échec reste mémorisé et rejoué. `timeout_s` < COMPILE_TIMEOUT_S (part restante d'une
    échéance commune, direct_check) : une expiration n'est PAS mémorisée — elle tient à ce
    délai réduit, pas aux entrées."""
    key = student_build_key(cmd, cwd, env, inputs, case_dir)
    known = STUDENT_BUILDS.get(key)
    if known is not None and known.replayable():
        if not known.succeeded() or restore_artifact(known.artifact, artifact):
            replay_output(out_path, known.out_text)
            replay_output(err_path, known.err_text)
            if known.expired:
                EXIT_STATE.expired = True
            if known.killed:
                EXIT_STATE.killed_by_signal = True
            event("compilation_rejouee" if known.succeeded() else "echec_compilation_rejoue",
                  case=EXIT_STATE.case)
            return known.code, known.expired
    # Travailleur tué sous un pilote qui survit (gcc → cc1, go build → compile : sortie 1, comme
    # un vrai diagnostic). Le stderr du compilateur est ici celui du CODE SOUMIS, qui peut en
    # imprimer la signature (cf. tool_killed) : le seul indice est le compteur d'OOM du cgroup,
    # qu'il ne fait monter qu'en épuisant VRAIMENT la mémoire — cause non concluante de toute
    # façon. Seule la compilation tourne pendant ce relevé (le superviseur l'attend).
    oom_before = oom_kills()
    code, expired = run_proc(cmd, cwd, env, timeout_s, out_path, err_path,
                             preexec_student_compile)
    killed = (code is not None and code != 0 and not expired
              and oom_killed_during(oom_before, oom_kills()))
    if killed:
        EXIT_STATE.killed_by_signal = True
    if EXIT_STATE.lost or (expired and timeout_s < COMPILE_TIMEOUT_S):
        return code, expired
    build = StudentBuild(code, expired, read_capped(out_path), read_capped(err_path),
                         killed=killed)
    if build.succeeded() and not keep_artifact:
        return code, expired
    if build.succeeded():
        build.artifact = (known.artifact if known is not None and known.succeeded()
                          else save_artifact(artifact, key))
        if build.artifact is None:
            return code, expired
    elif known is not None and known.succeeded():
        # Entrées identiques, réussite déjà constatée : cet échec vient de l'environnement (la
        # restauration a échoué, faute de place) — la réussite reste celle que l'on rejoue.
        return code, expired
    elif known is not None and known.inconclusive() and build.inconclusive():
        build.occurrences = known.occurrences + 1
    STUDENT_BUILDS[key] = build
    return code, expired


def set_owner_mode(fpath, uid, gid, mode, dir_mode=None):
    """chown + chmod par DESCRIPTEUR, ouvert sans suivre de lien et sans bloquer.

    root pose ces droits dans des dossiers que le code soumis a pu toucher : par chemin, un
    lien pose a la place d'un fichier lui faisait changer la CIBLE. Ici un lien echoue (ELOOP,
    une OSError : panne d'environnement imputable, donc une note), et ce qui est change est
    exactement ce qui a ete ouvert. `dir_mode` s'applique si c'est un dossier."""
    fd = os.open(fpath, os.O_RDONLY | O_NO_LINK)
    try:
        st = os.fstat(fd)
        os.fchown(fd, uid, gid)
        os.fchmod(fd, dir_mode if (dir_mode is not None
                                       and stat.S_ISDIR(st.st_mode)) else mode)
    finally:
        os.close(fd)


def set_owner_mode_tree(tree_root, uid, gid, file_mode, dir_mode):
    """set_owner_mode sur un arbre, racine comprise. Un lien n'est ni suivi ni modifie."""
    if os.path.islink(tree_root):
        return
    for r, ds, fs in walk_tree(tree_root):
        for ident in ds + fs:
            fpath = os.path.join(r, ident)
            if not os.path.islink(fpath):
                set_owner_mode(fpath, uid, gid, file_mode, dir_mode)
    set_owner_mode(tree_root, uid, gid, dir_mode, dir_mode)


def chown_tree(tree_root, uid, gid):
    """chown recursif, racine comprise — sans suivre aucun lien (cf. lock_sources)."""
    if os.path.islink(tree_root):
        return
    for r, ds, fs in walk_tree(tree_root):
        for ident in ds + fs:
            os.chown(os.path.join(r, ident), uid, gid, follow_symlinks=False)
    os.chown(tree_root, uid, gid)


def student_build_dir(case_dir):
    """Chantier de compilation ETUDIANT : ne contient que son code, et lui appartient."""
    d = os.path.join(case_dir, "etu_build")
    os.makedirs(os.path.join(d, "home"), exist_ok=True)
    os.makedirs(os.path.join(d, "tmp"), exist_ok=True)
    chown_tree(d, STUDENT_UID, STUDENT_GID)
    os.chmod(d, 0o700)
    return d


def write_private(fpath, src_text):
    """Fichier SECRET (noteur : harnais + nonce) en 0600 root DES SA CREATION.

    Ouvert puis ecrit en 0644 par defaut, il restait lisible de tous pendant toute la fenetre
    des compilations — le chmod d'apres-coup fermait la porte apres le passage.

    Une OSError de l'ECRITURE ou de la FERMETURE (write/flush, ou close qui vide le tampon) n'a
    pas de `filename` : sur un tmpfs, c'est elle qui echoue quand les octets manquent — l'open
    ne reserve rien. Relevee avec `filename=fpath`, pour que grader_fs_full reconnaisse le tmpfs
    du noteur (exception_cause : « interrompu ») ; sans lui, la saturation devenait
    « environnement », un 0 imputé à l'étudiant. Seul ecrivain du superviseur sur ce tmpfs avec
    l'ouverture de `grader.err` (run_pair) et la creation des dossiers, qui portent le chemin."""
    fd = os.open(fpath, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(src_text)
    except OSError as e:
        if e.filename is not None:
            raise
        raise OSError(e.errno, e.strerror, fpath) from e


def lock_src_dir(case_dir):
    """Bloque la TRAVERSEE de src/ (harnais marque compris) avant toute compilation etudiante.
    root, lui, lit a travers ; le processus etudiant recoit EACCES."""
    src = os.path.join(case_dir, "src")
    if os.path.isdir(src):
        os.chown(src, 0, 0)
        os.chmod(src, 0o700)


def preexec_compile():
    """preexec_fn des compilations du mode evaluate (root) : groupe de processus dédié —
    sans setsid, killpg au timeout échouait (le compilateur partage le pgid du superviseur)
    et proc.wait() bloquait jusqu'au budget mural du conteneur (502 au lieu d'un verdict
    « Échec de compilation »). Pas de rlimit FSIZE, NOFILE ou NPROC (un binaire de debug peut
    dépasser FSIZE) ; RLIMIT_CORE est posée par oom_victim_first, comme pour tout lancement.

    umask 077 : le compilateur cree le binaire du NOTEUR (harnais et nonce) ; avec l'umask par
    defaut, il naissait en 0755 et restait lisible de tous jusqu'au chmod 0500.

    Victime de l'OOM après le code soumis (mark_oom_victim, OOM_ADJ_TRUSTED) : un compilateur
    qui hériterait du -1000 du superviseur serait intuable."""
    mark_oom_victim(OOM_ADJ_TRUSTED)
    os.setsid()
    os.umask(0o077)


def open_output(path):
    """Ouvre un fichier de sortie SANS suivre un lien symbolique. Défense en profondeur : les
    sorties vivent dans des dossiers root (/box/.sorties en 0700 en mode exec, le dossier du
    cas en mode evaluate), mais un chemin que l'UID étudiant pourrait un jour atteindre ne doit
    pas pouvoir faire écrire root ailleurs par un lien.
    Si le chemin EST un lien, O_NOFOLLOW échoue : on le retire et on recommence — sans ça,
    l'OSError remontait jusqu'en haut et le job entier répondait 502."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
    try:
        return os.fdopen(os.open(path, flags, 0o600), "wb")
    except OSError:
        try:
            os.unlink(path)
        except OSError:
            pass
        return os.fdopen(os.open(path, flags, 0o600), "wb")


def drain_pipe(src, dst, cap=OUTPUT_FILE_CAP, tail_bytes=PUMP_TAIL_BYTES,
               state=None, grader_fs=False):
    """Recopie un tube du processus exécuté vers son fichier de sortie, côté ROOT.

    MIROIR de read_capped : au-delà du plafond, on garde la TÊTE puis la QUEUE. Les pompes
    servent au mode exec, dont le verdict encadré par nonce est en FIN de sortie, et aux
    compilations et outils, dont le diagnostic utile l'est souvent aussi (le nonce du mode
    notation, lui, va sur `grader.err`, sans pompe) ; n'écrire que la tête les perdait. La
    queue est tamponnée en RAM dans un deque borné : quelques dizaines de Kio par flux.

    On ne cesse JAMAIS de lire avant l'EOF, et on ne ferme pas le tube : le remplir bloquerait
    le processus, le fermer le tuerait par SIGPIPE. Une erreur d'écriture (tmpfs saturé) fait
    donc passer en lecture seule, pas en fermeture. `grader_fs` : `dst` est sur le tmpfs du
    NOTEUR, où une saturation est une panne de plateforme (cf. write_lost)."""
    written = 0
    tail = collections.deque(maxlen=tail_bytes)
    dropped = 0
    writable = True
    head_open = True
    # Octets de la tête écrits depuis sa dernière fin de ligne (None : plus que la queue n'en
    # garde, inutile de les retenir). Les lectures d'un tube rendent des blocs PLEINS, et le
    # plafond (32 Mio) en est un multiple : il tombe le plus souvent pile en fin de bloc, et
    # le bloc qui le franchit est alors le suivant, vide côté tête. Couper seulement ce bloc
    # laissait la tête finir au milieu d'une ligne ; on retire donc aussi ce reste déjà écrit.
    since_nl = b""
    try:
        while True:
            chunk = src.read(65536)
            if not chunk:
                break
            if writable and head_open:
                part = chunk[: cap - written]
                if len(part) < len(chunk):
                    # Le plafond tombe DANS ce bloc : la tête se ferme DÉFINITIVEMENT, coupée
                    # à la dernière fin de ligne. Coupée à l'octet près, le marqueur de
                    # troncature scinderait la ligne en cours — et si c'est une ligne du
                    # verdict encadré par nonce (mode exec), il ne la reconnaît plus : une
                    # réponse juste serait notée fausse. DÉFINITIVEMENT, parce que la coupe
                    # laisse written < cap : sans ce verrou, un bloc suivant assez court
                    # repartait dans la tête, qui devenait discontinue — et le DERNIER bloc,
                    # celui qui porte la fin du verdict, pouvait s'y retrouver AVANT le
                    # marqueur, hors de la fenêtre que read_capped relit. Même erreur, par un
                    # autre chemin.
                    head_open = False
                    cut_at = part.rfind(b"\n")
                    part = part[: cut_at + 1] if cut_at >= 0 else b""
                try:
                    retracted = b""
                    if not head_open and not part and since_nl:
                        # Aucune fin de ligne dans ce bloc : la coupe recule à la dernière fin
                        # de ligne DÉJÀ écrite, et la ligne entamée passe dans la queue.
                        dst.seek(written - len(since_nl))
                        dst.truncate()
                        written -= len(since_nl)
                        retracted = since_nl
                    dst.write(part)
                    written += len(part)
                    last_nl = part.rfind(b"\n")
                    if last_nl >= 0:
                        since_nl = part[last_nl + 1:]
                    elif since_nl is not None:
                        since_nl += part
                    if since_nl is not None and len(since_nl) > tail_bytes:
                        since_nl = None
                except (OSError, ValueError) as e:
                    writable = False      # tmpfs saturé / fichier refermé : on continue à LIRE
                    part = b""
                    retracted = b""
                    write_lost(state, e, grader_fs)
                chunk = retracted + chunk[len(part):]
            if chunk:
                dropped += len(chunk)
                tail.extend(chunk)
        if writable and dropped:
            kept = bytes(tail)
            dropped -= len(kept)
            # MÊME libellé que read_capped, au mot près : un seul texte signale une sortie
            # tronquée, où qu'elle ait été coupée.
            marker = ("\n… %s : %d octets)\n"
                      % (TRUNCATION_MARKER, written + dropped + len(kept))).encode("utf-8")
            try:
                dst.write(marker)
                dst.write(kept)
            except (OSError, ValueError) as e:
                write_lost(state, e, grader_fs)
    except (OSError, ValueError):
        pass          # tube rompu : le processus est mort, rien de plus à lire


def write_lost(state, e, grader_fs):
    """Une pompe n'a pas pu écrire : sortie perdue (`lost`, cause « espace »), sauf saturation
    du tmpfs du NOTEUR (`grader_fs`), panne de plateforme (note_grader_fs_full)."""
    if state is None:
        return
    if grader_fs and isinstance(e, OSError) and e.errno in FULL_ERRNOS:
        note_grader_fs_full(state, "écriture des sorties du noteur impossible")
    else:
        state.lost = True


def run_proc(cmd, cwd, env, timeout_s, out_path, err_path, preexec, stdin_path=None):
    """Exécute cmd, sorties vers fichiers, kill du groupe au timeout. → (exit, timed_out).

    Les sorties passent par des TUBES que le superviseur (root) recopie dans les fichiers : le
    processus exécuté NE DOIT PAS tenir de descripteur sur ce que le superviseur relit ensuite.
    Un fichier régulier passé directement en stdout lui en donnait un, inscriptible ET
    POSITIONNABLE (open_output n'ouvre pas en O_APPEND) : lseek+write, pwrite64 ou ftruncate
    permettaient de RÉÉCRIRE après coup des octets déjà émis — le verdict encadré par nonce du
    mode exec compris, et sans jamais lire le fichier (sa relecture par chemin reste refusée)
    ni connaître le nonce. Les droits 0600 root ne
    protégeaient rien : ils ne sont vérifiés qu'au open(2). Les octets déjà consommés par root
    sont, eux, hors d'atteinte par construction."""
    stdin = open(stdin_path, "rb") if stdin_path else subprocess.DEVNULL
    # PAS de `with` sur ces deux fichiers : c'est ROOT qui les écrit depuis le passage aux
    # tubes, donc leur tampon peut contenir des octets non écrits. Sur un /box saturé, le
    # close() implicite du `with` RELÈVE l'OSError que le flush vient de laisser (CPython garde
    # les octets en tampon et refait le flush à la fermeture) — l'exception remplaçait alors la
    # valeur de retour, devenait « Erreur interne du noteur », et sur un CANARI une accusation
    # de falsification pour une simple saturation. On ferme donc soi-même, en avalant l'erreur.
    out = err = None
    state = EXIT_STATE          # état DU CAS en cours, capturé une fois pour toutes
    # Sorties d'un outil du NOTEUR (compilation, sonde) : sur son tmpfs, une saturation y est
    # une panne de plateforme (grader_fs_full), pas une perte imputable.
    grader_fs = on_grader_fs(out_path) or on_grader_fs(err_path)
    try:
        out, err = open_output(out_path), open_output(err_path)
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, stdin=stdin,
                                preexec_fn=oom_victim_first(preexec))
        if stdin is not subprocess.DEVNULL:
            stdin.close()
        pumps = [threading.Thread(target=drain_pipe,
                                  args=(proc.stdout, out, OUTPUT_FILE_CAP,
                                        PUMP_TAIL_BYTES, state, grader_fs), daemon=True),
                 threading.Thread(target=drain_pipe,
                                  args=(proc.stderr, err, OUTPUT_FILE_CAP,
                                        PUMP_TAIL_BYTES, state, grader_fs), daemon=True)]
        for pump in pumps:
            pump.start()
        try:
            code, timed_out = proc.wait(timeout=timeout_s), False
            if code is not None and code < 0:
                state.killed_by_signal = True      # subprocess rend -N pour un signal
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                # Pas de groupe dédié (preexec sans setsid) : au moins tuer le processus
                # lui-même, sinon proc.wait() bloque pour toujours et tout le job meurt en 502.
                proc.kill()
            proc.wait()
            code, timed_out = None, True
            state.expired = True
        # Le processus noté est mort, mais ses DESCENDANTS peuvent encore tenir ses tubes
        # ouverts, et drain_pipe reste alors bloqué dans read() jusqu'à l'EOF. On BALAYE
        # D'ABORD, puisque c'est précisément ce qui libère le tube : attendre avant de balayer
        # coûtait PUMP_JOIN_S (10 s) à CHAQUE exécution laissant un processus d'arrière-plan
        # — system("… &"), ProcessBuilder, exec.Command().Start() : du code étudiant tout à
        # fait ordinaire —, soit deux minutes sur une question à dix cas.
        #
        # Balayer tôt est aussi plus conforme à l'isolation voulue : le verdict ne tient qu'à
        # la sortie du processus noté, déjà émise, et les survivants ne doivent de toute façon
        # pas traverser vers le cas suivant. killpg ET kill_student_survivors : le premier
        # couvre les rejetons root de la compilation, le second ceux qui se sont échappés du
        # groupe par setsid.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        kill_student_survivors()
        purge_shared_dirs()
        due = time.monotonic() + PUMP_SWEEP_JOIN_S
        for pump in pumps:
            pump.join(timeout=max(0, due - time.monotonic()))
        if any(pump.is_alive() for pump in pumps):
            # Dernier recours : un survivant que ni le groupe ni l'UID étudiant n'ont attrapé.
            # Échéance BORNÉE — un fil encore vivant au fork du Popen suivant est un risque
            # (preexec_fn n'est pas sûr depuis un processus multithreadé), mais pendre ici
            # ferait tuer le conteneur au mur et perdrait TOUTE la notation.
            due = time.monotonic() + PUMP_JOIN_S
            for pump in pumps:
                pump.join(timeout=max(0, due - time.monotonic()))
        for pump, stream in zip(pumps, (proc.stdout, proc.stderr)):
            # Fermer un tube dont la pompe est ENCORE VIVANTE bloquerait : elle attend dans
            # read() en tenant le verrou du tampon, et close() doit l'acquérir — sans borne, ce
            # qui annulerait le join borné ci-dessus et ferait tuer le conteneur au mur (toute
            # la notation perdue). Le superviseur est éphémère : un descripteur laissé ouvert
            # disparaît avec lui.
            if not pump.is_alive():
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass
        return code, timed_out
    except OSError as e:
        # Un /box saturé fait échouer jusqu'à l'OUVERTURE des fichiers de sortie (ENOSPC sur
        # O_CREAT), et Popen peut lever (fork ENOMEM). Laisser remonter aurait rendu le cas
        # « Erreur interne du noteur » — accusation sur une saturation. On dégrade : pas de
        # sortie, donc pas de verdict « réussi » possible, mais rien d'imputable.
        if grader_fs_full(e):
            note_grader_fs_full(state, "ouverture des sorties du noteur impossible : %r" % e)
        else:
            state.lost = True
            event("espace_sature", case=state.case,
                  detail="ouverture des sorties ou lancement impossible : %r" % e)
        return None, False
    finally:
        saturated = grader_saturated = False
        for stream, stream_path in ((out, out_path), (err, err_path)):
            if stream is None:
                continue
            try:
                stream.close()
            except OSError as e:
                # Une saturation est UNE condition, pas une par flux.
                if grader_fs_full(e, stream_path):
                    grader_saturated = True
                else:
                    saturated = True
        if grader_saturated:
            note_grader_fs_full(state, "écriture des sorties du noteur impossible")
        if saturated:
            state.lost = True
            event("espace_sature", case=state.case,
                  detail="écriture des sorties impossible")


def run_aux_proc(*args, **kwargs):
    """run_proc pour un outil AUXILIAIRE dont l'expiration ou la mort ne dit RIEN du cas, et que
    le cas sait déjà traiter : `nm` sur le binaire soumis (expiré : aucun refus, ce n'est qu'un
    diagnostic). run_proc pose
    `expired`/`killed_by_signal` sur l'état DU CAS : sous forte charge, un `nm` expiré rendait
    tout le cas « non concluant » — un canari « fail » perdait sa force de preuve, ce qui
    pouvait mener à « incoherents », une accusation à tort. Ces drapeaux sont donc rendus
    tels qu'avant l'appel ; la perte d'une sortie (`lost`, disque saturé) reste comptée.

    Les autres outils du cas gardent run_proc : leur expiration ou leur mort a DÉJÀ un sens
    pour le cas, cohérent avec ces drapeaux — compilation du code soumis (échec non concluant),
    compilation du noteur (HARNESS_BUILD_ABORTED), javap, javac du serveur RPC et sondes des
    noms réservés (cas interrompu, cf. platform_aborted)."""
    expired, killed = EXIT_STATE.expired, EXIT_STATE.killed_by_signal
    try:
        return run_proc(*args, **kwargs)
    finally:
        EXIT_STATE.expired, EXIT_STATE.killed_by_signal = expired, killed


def student_dir(case_dir, name):
    """Crée un dossier possédé par l'étudiant (sorties, HOME, TMP).

    Sans suivre de lien : `case_dir` peut appartenir à l'étudiant (work/tmp), et le code soumis
    y a pu tourner avant (seconde source d'API, contre-vérification). Un lien ou un fichier posé
    à la place du dossier est retiré, et les droits sont posés par descripteur (set_owner_mode,
    O_NOFOLLOW) : par chemin, root les posait sur la CIBLE du lien."""
    path = os.path.join(case_dir, name)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        st = None
    if st is not None and not stat.S_ISDIR(st.st_mode):
        os.unlink(path)
        st = None
    if st is None:
        os.makedirs(path)
    set_owner_mode(path, STUDENT_UID, STUDENT_GID, 0o700, 0o700)
    return path


def reset_student_areas(case_dir):
    """Retire de `case_dir` tout ce que l'étudiant possède (work, etu_build, modules Go…), liens
    compris, puis recrée `work` vierge. Appelée avant une seconde tentative du cas, quand le code
    soumis a pu tourner : la tentative réécrit ses sources sous root dans ces dossiers, et un lien
    que le code soumis y aurait posé l'aurait fait écrire ailleurs. `case_dir` est à root (0755) :
    l'étudiant n'y crée rien, et ses processus sont tous tués à la fin de chaque paire. Chaque
    tentative recrée les dossiers qu'elle emploie (student_build_dir, `etu` en Go)."""
    for entry in os.listdir(case_dir):
        path = os.path.join(case_dir, entry)
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            os.unlink(path)
        elif st.st_uid == STUDENT_UID:
            # remove_tree, pas shutil.rmtree : récursif, il levait RecursionError sur une
            # arborescence profonde que le code soumis venait de creuser (cf. remove_tree).
            remove_tree(path)
    student_dir(case_dir, "work")


# tmpfs DÉDIÉ au noteur (monté par DockerSandbox, root 0700, borné en taille et en inodes, sous
# un parent fermé à l'UID étudiant : grader_fs_parent) :
# il porte TOUT ce qui dépend du harnais ou du noteur — sources et binaire du noteur, sondes des
# noms réservés, sorties de sa compilation et fichiers temporaires de ses outils (TMPDIR, HOME,
# cache Go du noteur), `grader.err`, ses HOME/TMP d'exécution —, un dossier par cas
# (grader_private_path).
#
# Le code soumis tourne avec case_dir pour cwd (run_pair), en 0755. Posés dans case_dir, ces
# fichiers restaient visibles par `ls`/`stat` même en 0600, et leur TAILLE (source du noteur,
# binaire) ou leur PRÉSENCE (sonde, posée seulement quand le harnais nomme une fonction soumise
# — jamais pour un canari) distinguait un canari d'un cas réel. Rangés dans un sous-dossier
# fermé de case_dir, ils trahissaient encore le harnais par les NUMÉROS D'INODE : sur un tmpfs,
# chaque création prend le numéro suivant d'un compteur PROPRE AU SYSTÈME DE FICHIERS (mesuré
# sur le noyau 6.6 : deux tmpfs ont des compteurs indépendants). Les créations du noteur dans
# /box décalaient donc celles du code soumis qui suivaient : en C/C++, `ino(noteur_prive) -
# ino(etu_build)` changeait de signe selon que la sonde (cas réel seulement) avait tourné, et en
# Java `ino(etu_src/MooditServer.java) - ino(javap.err)` comptait les classes du noteur. Sur un
# système de fichiers À PART, les créations du noteur ne touchent plus le compteur de /box : à
# soumission égale, la suite des créations dans /box est la même pour un canari et un cas réel.
#
# Le dossier du cas sur ce tmpfs est root 0700 à sa création, root:<gid du noteur> en 0710 au
# lancement (grader_private_ready) : le noteur le traverse sans le lister ni le modifier. Il est
# créé au DÉBUT de chaque cas, au même point pour un canari et un cas réel (execute_case) : créé
# à la première étape qui en avait besoin — la sonde des noms réservés C/C++, cas réels
# seulement, avant le chantier du code soumis ; la compilation du noteur, après lui, pour un
# canari —, son ordre de création se lisait dans les dates (mtime de la racine du tmpfs contre
# ctime de etu_build).
#
# Le tmpfs est monté SOUS un parent, grader_fs_parent, que l'UID étudiant ne traverse pas
# (root:<gid du noteur> en 0710, posé par grader_fs_ready ; root 0700 dans les images). Monté à
# la racine (/noteur), il restait sondable malgré une racine en 0710 : stat(2) et statfs(2)
# n'exigent que la TRAVERSÉE des dossiers parents, et `/` l'est — statfs("/noteur") donnait au
# code soumis les blocs et inodes libres du noteur (taille de son binaire, de sa compilation),
# stat("/noteur") la date de sa dernière création. Mesuré dans les images (noyau 6.6) : parent
# en 0710 root:<gid du noteur>, statvfs et stat du tmpfs rendent EACCES à un autre UID, et
# réussissent pour le noteur. La racine du tmpfs est aussi root:<gid du noteur> en 0710.
GRADER_PRIVATE = "/opt/moodit/prive/noteur"


def grader_fs_parent():
    """Dossier parent du tmpfs du noteur (cf. GRADER_PRIVATE). FONCTION PURE (testée)."""
    return os.path.dirname(os.path.normpath(GRADER_PRIVATE))


def grader_fs_ready():
    """Parent et racine du tmpfs du noteur : root:<gid du noteur>, 0710, avant le premier cas —
    le noteur les traverse jusqu'à son dossier, l'UID étudiant ne traverse pas le parent, et ne
    peut donc ni stat ni statfs le tmpfs. Le gid du noteur est tiré au sort à chaque conteneur
    (randomize_student_uid) : l'image ne peut pas le poser, elle livre le parent en root 0700.
    Sans ce montage (tests unitaires hors conteneur), rien à faire."""
    if os.path.isdir(GRADER_PRIVATE) and not os.path.islink(GRADER_PRIVATE):
        set_owner_mode(grader_fs_parent(), 0, grader_uid(), 0o710, 0o710)
        set_owner_mode(GRADER_PRIVATE, 0, grader_uid(), 0o710, 0o710)


def grader_private_path(case_dir):
    """Chemin du dossier privé du noteur pour le cas `case_dir` (cf. GRADER_PRIVATE) : même nom
    que le dossier du cas — aléatoire une fois hide_case_dirs passé —, sur le tmpfs du noteur.
    FONCTION PURE (testée)."""
    return os.path.join(GRADER_PRIVATE, os.path.basename(os.path.normpath(case_dir)))


def grader_private_dir(case_dir):
    """Dossier privé du noteur pour ce cas (cf. GRADER_PRIVATE), créé root 0700 : fermé à
    tous dès sa naissance, ouvert au seul noteur par grader_private_ready avant le lancement."""
    path = grader_private_path(case_dir)
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def grader_private_ready(case_dir):
    """Juste avant le couple noteur/étudiant : root:<gid du noteur>, 0710 — traversable par le
    noteur (son binaire, son HOME/TMP), ni listable ni modifiable par lui, fermé à l'étudiant.
    Par descripteur, sans suivre de lien (set_owner_mode)."""
    path = grader_private_dir(case_dir)
    set_owner_mode(path, 0, grader_uid(), 0o710, 0o710)
    return path


def grader_build_env(case_dir, env):
    """Environnement des outils ROOT qui travaillent pour le NOTEUR (sondes des noms réservés,
    compilation du noteur) : HOME, TMPDIR et caches dans son dossier privé, sur son tmpfs
    (cf. GRADER_PRIVATE). Avec `env` (base_env), gcc écrivait ses fichiers temporaires dans
    case_dir/tmp_build, `go build` son cache dans /box/gocache et son dossier de travail dans le
    même TMPDIR : autant de créations dans /box, entre celles du code soumis, dont le nombre
    pouvait suivre le harnais. Les dossiers sont créés root 0700."""
    private = grader_private_dir(case_dir)
    home, tmp = os.path.join(private, "home_build"), os.path.join(private, "tmp_build")
    for d in (home, tmp):
        os.makedirs(d, mode=0o700, exist_ok=True)
    return dict(env, HOME=home, TMPDIR=tmp,
                GOCACHE=os.path.join(GRADER_PRIVATE, "gocache"),
                GOPATH=os.path.join(GRADER_PRIVATE, "gopath"),
                CARGO_TARGET_DIR=os.path.join(private, "target"))


def grader_dir(parent, name):
    """Dossier privé du NOTEUR (HOME, TMP) : 700 à son UID, sous `parent` — le dossier privé du
    noteur (GRADER_PRIVATE), hors de la vue du code soumis.

    Jamais sous work/ : ce dossier appartient à l'étudiant, qui pouvait y renommer le dossier
    du noteur pendant l'exécution et poser le sien à la place."""
    path = os.path.join(parent, name)
    os.makedirs(path, exist_ok=True)
    os.chown(path, grader_uid(), grader_uid())
    os.chmod(path, 0o700)
    return path


def base_env(case_dir):
    """Environnement de BASE d'un cas. Il sert tel quel aux outils lancés par root pour le CAS
    (javap, javac du serveur Java), et il est DÉRIVÉ, avec un HOME et un
    TMPDIR propres, en g_env (noteur, dans son dossier privé) et s_env (étudiant) pour
    run_pair. La compilation du noteur et les sondes des noms réservés prennent
    grader_build_env (tout sur le tmpfs du noteur), celle du code soumis student_build_env."""
    return {
        # PATH de l'IMAGE (toolchains sous /opt/java, /usr/local/go…), pas une liste codée en dur.
        "PATH": os.environ.get("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"),
        "HOME": os.path.join(case_dir, "home_build"),
        "LANG": "C.UTF-8",
        "GOCACHE": os.path.join(BOX, "gocache"),
        "GOPATH": os.path.join(BOX, "gopath"),
        "GOFLAGS": "-mod=mod",
        "CARGO_HOME": os.path.join(BOX, "cargo"),
        "CGO_ENABLED": "0",
        "CARGO_TARGET_DIR": os.path.join(case_dir, "target"),
        "MONO_PATH": "/opt/moodit",
        "RUSTUP_HOME": "/usr/local/rustup",
        "TMPDIR": os.path.join(case_dir, "tmp_build"),
    }


def lock_sources(src_dir):
    """Sources (harnais compris) illisibles par l'etudiant — root, 700.

    Ne SUIT AUCUN lien : root qui parcourt un lien pose par l'etudiant verrouillait la cible —
    tout le systeme de fichiers du conteneur pour un lien vers /. Une racine qui est un lien
    est ignoree ; un lien rencontre est change sans etre suivi (lchown), jamais chmode."""
    if os.path.islink(src_dir):
        return
    for root, dirs, files in walk_tree(src_dir):
        for name in dirs + files:
            path = os.path.join(root, name)
            os.chown(path, 0, 0, follow_symlinks=False)
            if not os.path.islink(path):
                os.chmod(path, 0o700)
    os.chown(src_dir, 0, 0)
    os.chmod(src_dir, 0o700)


def first_lines(text, pattern, count=6):
    """Les quelques lignes à partir du premier match (détail d'échec lisible)."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if re.search(pattern, line):
            return "\n".join(lines[i:i + count])[:1500]
    return None


class CaseOutcome:
    def __init__(self, passed, detail=None, ran=False, timed_out=False, skipped=False,
                 killed=False, cause=None, harness_build=False):
        self.passed = passed
        # Le NOTEUR (bouchons générés + harnais) n'a pas compilé, le code soumis si. Pour un
        # canari, dont le harnais est fixe, la cause est forcément le générateur de bouchons :
        # cause non concluante, jamais une accusation (cf. inconclusive).
        self.harness_build = harness_build
        # Sorties perdues sur un espace de travail saturé (execute_case, EXIT_STATE.lost) : raison
        # « environnement » pour l'étudiant (case_reason), le cas restant noté.
        self.workspace_lost = False
        # Cause d'un cas qui n'a pas de verdict ordinaire (None sinon). NON IMPUTABLES au code
        # soumis, et seules à rendre le job « incomplet » (cf. grading_incomplete) :
        #   "erreur"       exception de LOGIQUE du superviseur pendant le cas (sauté) ;
        #   "interrompu"   la plateforme l'a interrompu sans verdict : compilation du noteur ou
        #                  outil expirés ou tués — par un signal, ou leur travailleur sous un
        #                  pilote qui sort en 1 (cf. tool_killed, platform_aborted) —, ou tmpfs
        #                  du NOTEUR saturé (note_grader_fs_full : sources, sorties, compilation,
        #                  grader.err ; exception_cause) ; jamais provocable par le code soumis,
        #                  refusé en amont par des bornes et qui n'écrit pas sur ce tmpfs.
        # IMPUTABLES (le cas est noté, en échec ; un canari ainsi sauté n'accuse pas) :
        #   "budget"       budget global de la notation épuisé avant le cas (sauté) ;
        #   "espace"       /box saturé par le code soumis, avant le cas ou par sa compilation
        #                  avant celle du noteur (require_box_room) (sauté) ;
        #   "environnement" OSError pendant le cas : disque, liens ou processus que l'étudiant
        #                  partage et peut provoquer (sauté).
        # À REVOIR (ni note ni reprise : la tentative va à l'enseignant, cf. needs_review) :
        #   "revoir"       le harnais n'a pas pu TOURNER contre le code soumis pour une autre
        #                  raison que sa compilation seule ratée (sauté) : API de l'énoncé
        #                  absente ou différente, noteur qui ne compile pas, refus de
        #                  l'extraction. Un 0 n'est mis que si le harnais a tourné et rendu faux.
        self.cause = cause
        self.detail = detail
        self.ran = ran  # le run a eu lieu (≠ échec de compilation) — utilisé par les canaris
        self.timed_out = timed_out  # temps limite dépassé — utilisé par le verdict des canaris
        # cas NON JUGÉ (budget, espace, sortie perdue, erreur du noteur) : il a pu TOURNER
        # avant (ran=True) ; canary_verdict ne le juge pas pour autant.
        self.skipped = skipped
        self.killed = killed  # mort PAR SIGNAL (OOM, SIGSEGV) — cause non concluante


class SubmissionRefused(Exception):
    """Refus du code soumis décidé pendant l'EXTRACTION, avant toute compilation.

    Les fonctions pures d'extraction et de génération (signatures, héritage, arités réduites)
    tournent dans le superviseur, à chaque cas, hors de tout délai : une forme du code soumis
    qui y fait exploser la mémoire ou le temps (milliers de paramètres par défaut, chaîne
    d'héritage de milliers de classes) tuait le conteneur — un 502 « sans verdict » provoqué par
    l'étudiant. Une borne dépassée lève ceci depuis le fond de ces fonctions, et execute_case en
    fait le refus du cas, exactement comme les refus que rendent les runners (« Aucune fonction
    exploitable… ») : un échec noté avec ce message, jamais une erreur interne ni un faux
    verdict. Le message s'adresse à l'étudiant et au prof.

    Une borne qui lève ceci ne dépend que du CODE SOUMIS, jamais du harnais : canaris et cas
    réels sont alors refusés ensemble, et un refus des seuls canaris, à côté d'un cas réel vert,
    ne peut pas passer pour une falsification (cf. canary_verdict)."""


# Début du message d'un code soumis qui ne compile pas SEUL (sa compilation à lui, avant tout
# code généré) : la seule issue sans exécution qui reste une note (0, avec le diagnostic du
# compilateur). Tout autre échec avant le harnais est « à revoir » (needs_review).
STUDENT_BUILD_ERROR = "Échec de compilation"
# Début du message d'un code soumis qui compile seul mais pas avec le serveur généré depuis l'API
# de l'énoncé : il ne fournit pas ce que le harnais appelle (ou pas sous cette forme).
API_MISMATCH = "Le code soumis compile, mais pas contre l'API de l'énoncé"
# Code de départ de la question (job.json, `start_code`) : l'API que le harnais appelle est lue
# DANS LUI (api_source), plus dans le code soumis — le compilateur résout ensuite les appels du
# serveur sur le code de l'étudiant, quelle que soit sa forme. Vide : repli sur le code soumis.
START_CODE = ""


# Ligne du NOTEUR (sur son stderr, que le code soumis n'écrit pas) : le serveur a répondu qu'un
# membre de l'API qu'appelle le harnais est absent du code soumis (réflexion C#). Le cas va à
# l'enseignant (finish_rpc_pair). Le serveur étant le processus de l'étudiant, il peut forcer
# cette réponse : il obtient une relecture, jamais un « réussi ».
API_ABSENT_LINE = "[MOODIT] api absente : "


def api_absent_member(grader_err):
    """Membre de l'API signalé absent par le noteur (API_ABSENT_LINE), ou None. PURE (testée)."""
    for line in (grader_err or "").splitlines():
        if line.startswith(API_ABSENT_LINE):
            return line[len(API_ABSENT_LINE):].strip()[:200]
    return None


def api_absent_message(member):
    """Message d'un membre de l'API que le serveur n'a pas trouvé. PURE."""
    return (API_MISMATCH + " : `%s`, que le harnais appelle, est absent du code soumis (ou n'y "
            "a pas cette signature)." % member)


# Détail d'un cas réel arrêté par son temps limite (exécution ou compilation), gardé à revoir.
TIME_LIMIT_REVIEW = ("Temps limite dépassé (exécution ou compilation) : code trop lent ou serveur "
                     "chargé, à trancher par l'enseignant")


# Raison d'un cas en échec, MONTRÉE À L'ÉTUDIANT (#116) : un code fixe, jamais le détail brut,
# qui peut citer le harnais (assertion, valeur attendue, source du noteur) — les tests sont cachés.
# Seule exception : l'erreur de compilation du code soumis SEUL (seul.*), qui ne contient que lui.
REASON_FAILED = "failed"              # harnais faux, ou exception pendant l'appel
REASON_COMPILE = "compile_error"      # le code soumis ne compile pas seul
REASON_CRASH = "crash"                # arrêt brutal par un signal pendant la notation. En RPC
                                      # (compilés), c'est le NOTEUR tué (mémoire) : un plantage
                                      # du code soumis, lui, rend « failed » (noteur qui relaie
                                      # « processus etudiant termine »). Libellé neutre côté front.
REASON_TIME_LIMIT = "time_limit"      # temps limite dépassé (exécution ou compilation)
REASON_BUDGET = "budget"              # non évalué : budget de la notation épuisé
REASON_NOT_GRADED = "not_graded"      # le harnais n'a pas pu tourner (relecture)
REASON_TAMPERING = "tampering"        # canaris incohérents
REASON_ENVIRONMENT = "environment"    # espace de travail saturé ou modifié par le code soumis
REASON_PLATFORM = "platform"          # panne de la plateforme (job incomplet, jamais noté)
REASON_DETAIL_CAP = 1500


def case_reason(outcome, canaries):
    """(raison, détail sûr ou None) d'un cas RÉEL, pour l'étudiant. (None, None) s'il a réussi.
    FONCTION PURE (testée)."""
    if canaries == "incoherents":
        return REASON_TAMPERING, None
    if outcome.passed:
        return None, None
    cause = outcome.cause
    # La PLATEFORME d'abord : une compilation du noteur expirée est aussi « timed_out », mais ce
    # n'est pas le temps limite du code soumis.
    if cause in ("erreur", "interrompu"):
        return REASON_PLATFORM, None
    if cause in ("espace", "environnement"):
        return REASON_ENVIRONMENT, None
    # Avant tout texte : une compilation expirée du serveur généré porte le préfixe
    # STUDENT_BUILD_ERROR avec une sortie qui n'est pas celle du code soumis seul.
    if outcome.timed_out:
        return REASON_TIME_LIMIT, None
    # Sorties perdues sur un espace saturé (cf. execute_case, EXIT_STATE.lost) : ne pas envoyer
    # l'étudiant chercher un bogue de logique.
    if outcome.workspace_lost:
        return REASON_ENVIRONMENT, None
    if cause == "revoir":
        return REASON_NOT_GRADED, None
    if cause == "budget":
        return REASON_BUDGET, None
    detail = outcome.detail or ""
    if not outcome.ran and detail.startswith(STUDENT_BUILD_ERROR + " :\n"):
        # Sortie du compilateur sur le code soumis SEUL (le serveur généré expiré, lui, est
        # passé par timed_out plus haut).
        text = detail[len(STUDENT_BUILD_ERROR) + 3:].strip()
        return REASON_COMPILE, (text[:REASON_DETAIL_CAP] or None)
    if outcome.killed:
        return REASON_CRASH, None
    return REASON_FAILED, None


def needs_review(detail):
    """Un échec SANS exécution du harnais va-t-il à l'enseignant ? FONCTION PURE (testée).

    Règle de #116 : un 0 n'est mis que si le harnais a TOURNÉ et rendu faux (ou si le code
    soumis, compilé SEUL, ne compile pas : STUDENT_BUILD_ERROR, son erreur prouvée par le vrai
    compilateur). Toute autre issue sans exécution — API absente, noteur qui ne compile pas,
    refus de l'extraction, nom réservé… — n'est ni une note ni une panne à reprendre : la
    tentative est gardée « à revoir ». Une interruption de la plateforme (platform_aborted)
    reste « interrompu » (job incomplet, tentative à reprendre)."""
    text = detail or ""
    return not (platform_aborted(text) or text.startswith(STUDENT_BUILD_ERROR))


def api_mismatch_message(diagnostic):
    """Message d'un serveur qui ne compile pas alors que le code soumis compile seul. PURE."""
    return (API_MISMATCH + " : il ne fournit pas (ou pas sous cette forme) une fonction, une "
            "classe ou une méthode que le harnais appelle. Diagnostic du compilateur :\n"
            + redact_tokens(diagnostic or "")[:1500])


def run_with_api_sources(attempt, case_dir=None):
    """Note un cas avec l'API de l'ÉNONCÉ, puis, s'il le faut, avec celle du code soumis.

    `attempt(from_start)` → (CaseOutcome, None) ou (None, message), comme un runner ; True lit
    l'API dans START_CODE, False dans le code soumis (l'extraction d'avant #116). L'API de
    l'énoncé d'abord : les appels du serveur sont alors résolus par le compilateur sur le code de
    l'étudiant, quelle que soit sa forme (héritage, espaces de noms, surcharges…), au lieu
    d'être devinés dans son texte. Si elle ne permet pas de faire tourner le harnais (issue « à
    revoir » : code de départ sans l'API, signature différente…), l'API lue dans le code soumis
    est essayée à son tour — une question dont le code de départ ne déclare pas l'API reste
    notée comme avant. Si les deux échouent, le premier message, celui de l'énoncé, est rendu.
    Un refus levé par l'extraction (SubmissionRefused) compte comme une issue « à revoir ».
    `case_dir` : avant la seconde tentative, les dossiers de l'étudiant y sont remis à zéro
    (reset_student_areas) — la première a pu faire tourner le code soumis."""
    def guarded(from_start):
        try:
            return attempt(from_start)
        except SubmissionRefused as refusal:
            return None, str(refusal)

    if not START_CODE.strip():
        return guarded(False)
    first = guarded(True)
    if first[0] is not None or first[1] is None or not needs_review(first[1]):
        return first
    event("api_enonce_inutilisable", case=EXIT_STATE.case)
    if case_dir is not None:
        reset_student_areas(case_dir)
    # Drapeaux de la PREMIÈRE tentative (compilation du serveur de l'énoncé tuée ou expirée) :
    # ils ne doivent pas déteindre sur la seconde, sans quoi un « faux » de celle-ci passait pour
    # un cas tué (raison crash, contre-vérification sautée). Rendus si c'est la première qui sort.
    first_flags = (EXIT_STATE.expired, EXIT_STATE.killed_by_signal)
    EXIT_STATE.expired = EXIT_STATE.killed_by_signal = False
    second = guarded(False)
    if second[0] is None and second[1] is not None and needs_review(second[1]):
        EXIT_STATE.expired, EXIT_STATE.killed_by_signal = first_flags
        return first
    return second


def exception_cause(e):
    """Cause d'une exception attrapee pendant un cas : "environnement" ou "erreur". PURE (testee).

    Une OSError vient de l'ENVIRONNEMENT — disque plein, lien pose dans /box, table des processus
    saturee — que l'etudiant partage et peut provoquer : elle reste une note. Toute autre
    exception est un bogue de LOGIQUE du superviseur : seule celle-la rend la notation incomplete
    (502, tentative a reprendre). Ce bogue se declenche en traitant le code soumis (extraction des
    signatures, bouchons), qui peut donc le provoquer : execution-service le compte « sans
    verdict » (#116, S4), et un bogue deterministe sur une soumission honnete finit « a revoir ».

    Exception : une SATURATION du tmpfs du noteur (grader_fs_full — ecriture d'une source du
    noteur, que write_private releve avec son chemin, creation de son dossier) n'est pas
    l'environnement de l'etudiant, qui n'y ecrit pas :
    cause « interrompu », panne de plateforme (cf. note_grader_fs_full)."""
    if grader_fs_full(e):
        return "interrompu"
    return "environnement" if isinstance(e, OSError) else "erreur"


def job_incomplete(canaries, real_cases):
    """Le JOB est-il « incomplet » (502 sur le chemin interne) ? PURE (testee).

    Un verdict de FALSIFICATION l'emporte toujours : des canaris incoherents ne deviennent jamais
    une tentative a reprendre, meme si un cas a aussi subi une erreur interne."""
    return canaries != "incoherents" and grading_incomplete(real_cases)


def job_review(canaries, real_cases):
    """Le JOB est-il « à revoir » par l'enseignant (502 `a_revoir` sur le chemin interne) ? PURE
    (testée). Un cas réel n'a pas pu exécuter son harnais (cause « revoir », cf. needs_review).
    Une falsification (canaris incohérents) l'emporte, comme pour job_incomplete."""
    return canaries != "incoherents" and any(o.cause == "revoir" for o in real_cases)


def grader_killed(code, passed):
    """Le NOTEUR est-il mort par signal (OOM...) sans verdict ? PURE (testee).

    Cause NON CONCLUANTE : un canari « pass » tue par manque de memoire passait sinon pour un
    canari en echec, et faisait accuser de falsification une soumission dont un vrai cas avait
    reussi."""
    return code is not None and code < 0 and not passed


def grader_output_lost(code, passed):
    """Le NOTEUR est-il sorti en 0 SANS que son jeton nous parvienne ? PURE (testee).

    Les noteurs ne rendent 0 qu'apres avoir TENTE d'ecrire le jeton sur leur stderr, et ils
    rendent 0 MEME si cette ecriture echoue : un code 0 sans jeton veut dire que l'ecriture a
    echoue CHEZ LUI. Son stderr est `grader.err`, un fichier du tmpfs du NOTEUR
    (GRADER_PRIVATE), ouvert par root et passe au noteur en descripteur : seuls root et le
    noteur y ecrivent, l'echec est donc une saturation de ce tmpfs (panne de plateforme,
    cf. note_grader_output_lost) — ou la rlimit de fichier du noteur, si le harnais a ecrit
    FSIZE_LIMIT octets sur son stderr (EFBIG : SIGXFSZ est ignore, cf. demote_grader, sans
    quoi un noteur C/C++/Rust en mourait ; ce cas-la est reconnu a toute sortie, la sortie 0
    n'etant pas garantie quand le HARNAIS ecrit, cf. note_grader_output_lost). Chaque noteur
    doit ignorer l'echec de l'ecriture du JETON :
    en Rust, `eprintln!` paniquait (mesure : stderr sur un tmpfs plein, sortie 101 ; avec
    `let _ = writeln!`, sortie 0) et le cas echappait a ce diagnostic. Aucune erreur ne remonte
    au superviseur dans ce cas (la fermeture du fichier reussit), et le cas sortait en « Le
    harnais a renvoye faux » : l'etudiant et le prof cherchaient un bogue de logique
    inexistant. Le cas reste en echec (fail-closed) ; seul le diagnostic change."""
    return code == 0 and not passed


def note_grader_output_lost(code, passed, err_path=None):
    """Pose l'etat d'un cas dont le noteur n'a pas rendu de jeton, si sa sortie est perdue.

    `err_path` : le `grader.err` du couple. Arrive a FSIZE_LIMIT, c'est le HARNAIS qui a trop
    ecrit (EFBIG, rlimit du noteur) : sortie perdue, comme avant (« espace »), QUEL QUE SOIT le
    code de sortie du noteur. Le code soumis seul ne peut pas l'y pousser : le runtime genere du
    noteur borne a GRADER_RELAY_CAP tout texte venu de lui qu'il relaie (exception ou panique
    de la fonction notee, valeur citee par un `assert_eq!` ou un Parse). L'EFBIG ne laisse pas
    tous les noteurs sortir en 0 : en Rust, `eprintln!` panique (catch_unwind rend faux, sortie 1), en C# `Console.Error.WriteLine` leve
    une IOException (mesure : sortie 1 sous mono) — et limite a la sortie 0, le cas sortait
    « Le harnais a renvoye faux » ou le stderr de l'etudiant. Fail-closed : seul un cas SANS
    jeton est touche, jamais « reussi » ; sur un cas reel, il part A REVOIR (#116 : rien ne dit
    que le harnais a rendu faux, cf. execute_case), sur un canari il reste en echec.
    Les canaris n'en sont pas affectes : leur harnais, fixe, n'appelle aucune fonction soumise
    et n'ecrit rien qui en vienne ; le code soumis ne peut pas pousser leur `grader.err` au
    plafond. Sous le plafond, seule une sortie 0 sans jeton (grader_output_lost) dit une ecriture perdue
    sur le tmpfs du noteur, que le code soumis n'atteint pas : panne de plateforme
    (note_grader_fs_full, cause « interrompu »)."""
    if passed:
        return
    if err_path is not None and grader_err_at_cap(err_path):
        EXIT_STATE.lost = True
        EXIT_STATE.grader_err_capped = True
        event("espace_sature", case=EXIT_STATE.case,
              detail="noteur sans jeton : grader.err au plafond de taille")
        return
    if grader_output_lost(code, passed):
        note_grader_fs_full(EXIT_STATE, "noteur sorti en 0 sans jeton : écriture perdue sur son tmpfs")


# Borne de tout texte que le runtime généré d'un noteur relaie sur `grader.err` et qui peut
# venir du code soumis (ligne `[MOODIT] harnais:`, refus d'appel Java), suivie de
# GRADER_RELAY_MARK ; en octets (Go, Rust, C++) ou en caractères UTF-16 (Java, C#), coupée
# sans jamais séparer un caractère (recul à un début de caractère UTF-8, ou avant un haut
# substitut) : un morceau orphelin sortait en « � » ou « ? », et en Go la ligne passait la
# borne (l'octet orphelin devenait U+FFFD, 3 octets, au passage par []rune). Sans elle,
# une panique de 33 Mio du code soumis poussait `grader.err` au plafond FSIZE_LIMIT et le cas
# accusait le harnais (GRADER_ERR_CAPPED_DETAIL). Écrite en dur dans chaque modèle de noteur
# (Java, Go, Rust, C++, C#) : test_supervisor vérifie qu'ils la portent. Le noteur C n'a pas
# d'exception : ses messages de runtime sont fixes et ne citent rien du code soumis.
GRADER_RELAY_CAP = 4096
GRADER_RELAY_MARK = "...(message tronque)"

# Détail d'un cas dont le noteur n'a pas rendu de jeton, `grader.err` au plafond FSIZE_LIMIT
# (note_grader_output_lost, quel que soit le code de sortie) : le harnais a trop écrit sur sa
# sortie d'erreur. Texte montré.
GRADER_ERR_CAPPED_DETAIL = ("Sortie d'erreur du programme de correction saturée : le harnais "
                            "écrit trop (plafond de taille atteint), son verdict est perdu — "
                            "notation impossible")


def grader_err_at_cap(err_path):
    """`grader.err` a-t-il atteint la rlimit de fichier du noteur (FSIZE_LIMIT) ? Testée."""
    try:
        return os.path.getsize(err_path) >= FSIZE_LIMIT
    except OSError:
        return False


# Erreurs de SATURATION d'un système de fichiers (EDQUOT n'existe pas partout : tests Windows).
FULL_ERRNOS = frozenset(n for n in (errno.ENOSPC, getattr(errno, "EDQUOT", None))
                        if n is not None)

# Détail d'un cas interrompu par la saturation du tmpfs du NOTEUR (note_grader_fs_full). Neutre :
# ni l'étudiant ni le prof n'y sont pour rien. Texte montré.
GRADER_FS_FULL_DETAIL = ("Notation interrompue : l'espace de travail du programme de correction "
                         "est saturé (incident de la plateforme, sans rapport avec le code "
                         "soumis) — la correction est à reprendre.")


def on_grader_fs(path):
    """`path` est-il sur le tmpfs du noteur (GRADER_PRIVATE) ? FONCTION PURE (testée).
    Un descripteur (entier) ou None : non."""
    if not isinstance(path, (str, bytes, os.PathLike)):
        return False
    target = os.path.normpath(os.fsdecode(path))
    root = os.path.normpath(GRADER_PRIVATE)
    return target == root or target.startswith(root.rstrip(os.sep) + os.sep)


def grader_fs_full(e, path=None):
    """`e` est-elle une SATURATION (ENOSPC, EDQUOT) du tmpfs du noteur ? FONCTION PURE (testée).

    `path` : le fichier en cause quand l'exception ne le porte pas (écriture ou fermeture d'un
    flux) ; sinon `e.filename` (ouverture, création). Seuls root et le noteur écrivent sur ce
    tmpfs — jamais l'UID étudiant, qui ne le traverse pas —, et ce qu'ils y écrivent est borné
    (sources et binaire d'un noteur, dont les bouchons suivent l'API soumise bornée, cache Go,
    grader.err plafonné par la rlimit du noteur) : sa saturation est une panne de PLATEFORME.
    Rendue « espace » (« le code écrit trop de fichiers »), elle était imputée à l'étudiant."""
    return (isinstance(e, OSError) and e.errno in FULL_ERRNOS
            and on_grader_fs(path if path is not None else e.filename))


def note_grader_fs_full(state, detail):
    """Le tmpfs du noteur a saturé pendant ce cas : panne de PLATEFORME. execute_case en fait
    un cas INTERROMPU (cause « interrompu », GRADER_FS_FULL_DETAIL), non noté — le job est
    « incomplet » et la tentative est à reprendre (cf. grading_incomplete) —, et un canari
    ainsi interrompu n'accuse personne (sauté, et inconclusive)."""
    state.grader_lost = True
    event("noteur_sature", case=state.case, detail=detail)


# Diagnostic d'ÉCRITURE IMPOSSIBLE (ENOSPC, EDQUOT) d'un compilateur du NOTEUR : en fin de ligne,
# sauf mcs, reconnu par sa ligne entière `error CS0016: … Disk full. Path …`.
# Relevé dans les images (tmpfs de sortie et TMPDIR pleins, en octets ou en inodes) :
#   a.c:1:1: fatal error: error closing /t/cc2nL6dK.s: No space left on device      (gcc, g++)
#   Cannot create temporary file in /t/: No space left on device       (gcc ; SIGABRT : tool_killed)
#     = note: /usr/bin/ld: final link failed: No space left on device  (rustc → cc → ld)
#   rustc-LLVM ERROR: IO failure on output stream: No space left on device
#   error: couldn't create a temp dir: No space left on device (os error 28) at path "/t/rmeta…"
#   go: creating work dir: mkdir /t/go-build4005580816: no space left on device
#   compile: writing output: write $WORK/b023/_pkg_.a: no space left on device       (go build)
#   A.java:1: error: error while writing A: No space left on device                  (javac)
#   error CS0016: Could not write to file `a'. Disk full. Path /t/a.exe              (mcs)
# « Disk quota exceeded » est le strerror d'EDQUOT. Le code soumis ne peut pas forger ces lignes :
# il n'entre dans la source du noteur que par des IDENTIFIANTS (\w+, sans espace) et des types
# d'une liste fermée (bouchons générés), et aucun compilateur du noteur ne lit d'artefact soumis
# (pas de -r: vers une DLL soumise, pas de classpath, pas d'en-tête soumis — les en-têtes
# STANDARD que le code soumis inclut n'y entrent que par leur NOM, sans espace ni « : », cf.
# student_std_includes) : la phrase, ses espaces et le « : » qui la précède viennent du
# compilateur ou du harnais du prof.
GRADER_BUILD_FULL = re.compile(
    r": (?:No space left on device|no space left on device|Disk quota exceeded"
    r"|disk quota exceeded)(?: \(os error \d+\)(?: at path .*)?)?\r?$"
    r"|^error CS0016: .*\. Disk full\. Path \S.*$", re.M)

# Seuils sous lesquels le tmpfs du noteur est SATURÉ après une compilation du noteur en échec
# (grader_fs_exhausted). Taille : 15 % de la mémoire, au moins 128 Mo, et 4 096 inodes
# (DockerSandbox.graderSizeMb, GRADER_INODES) ; ce qui y SURVIT à un cas se réduit au cache Go
# du noteur (48 Mo et ~1 060 inodes à froid, puis rien : drop_new_cache_files), le reste est
# retiré avec le dossier du cas. Une compilation en échec ordinaire (vrai diagnostic du harnais)
# laisse donc au moins ~70 Mo et ~2 900 inodes libres, loin des seuils : ils ne la requalifient
# jamais. Sous 8 Mio, l'édition de liens d'un noteur ne tient plus (rustc : ~4 Mo mesurés pour
# un noteur minimal) ; sous 128 inodes, un `go build` à froid non plus (pic de 1 059). Ces seuils
# ne voient que la saturation qui DURE (cache Go, résidus) : les compilateurs retirent leurs
# fichiers temporaires en échouant (mesuré : rustc échoué à 1 Mio libre en laisse 1 016 Kio),
# d'où aussi la lecture du diagnostic (GRADER_BUILD_FULL), qui voit la saturation passagère.
GRADER_MIN_FREE_BYTES = 8 * 1024 * 1024
GRADER_MIN_FREE_INODES = 128


def grader_fs_exhausted():
    """Le tmpfs du noteur (GRADER_PRIVATE) est-il saturé, en OCTETS ou en INODES ? Testée
    (statvfs simulé). statvfs par ROOT : l'UID étudiant ne traverse pas le parent du montage
    (EACCES, cf. DockerSandbox.GRADER_FS) et n'y écrit rien ; un tmpfs illisible : non. Sans
    statvfs (tests Windows) : non."""
    statvfs = getattr(os, "statvfs", None)
    if statvfs is None:
        return False
    try:
        st = statvfs(GRADER_PRIVATE)
    except OSError:
        return False
    return (free_bytes_under(st.f_bavail, st.f_frsize, GRADER_MIN_FREE_BYTES)
            or st.f_favail < GRADER_MIN_FREE_INODES)


def note_grader_build_saturation(diagnostic):
    """Une compilation du NOTEUR (ou une sonde des noms réservés) vient d'échouer avec un
    diagnostic : était-ce la saturation du tmpfs du noteur ? Si oui, note_grader_fs_full — le
    cas devient INTERROMPU (execute_case) au lieu de « Le harnais ne compile pas » (0 définitif,
    classé BLOQUANT par deploy/check-compiled-harnesses.py) ou d'un nom innocent refusé. Testée.

    Deux signes, chacun suffisant : le diagnostic du compilateur (GRADER_BUILD_FULL, saturation
    passagère, que le compilateur efface en échouant) et l'état du tmpfs (grader_fs_exhausted,
    saturation qui dure). Le code soumis ne peut provoquer ni l'un ni l'autre : il n'écrit pas
    sur ce tmpfs (UID étudiant, parent fermé), ce que le noteur y compile est borné par l'API
    relayée (MAX_RELAYED_ENTRIES, MAX_RELAYED_PARAMS, MAX_FIELD_COPIES), et le diagnostic lu est
    celui du noteur, jamais celui de sa propre compilation (cf. GRADER_BUILD_FULL). Rend vrai si
    la saturation est notée."""
    if GRADER_BUILD_FULL.search(diagnostic or ""):
        note_grader_fs_full(EXIT_STATE, "compilation du noteur : écriture impossible sur son tmpfs")
        return True
    if grader_fs_exhausted():
        note_grader_fs_full(EXIT_STATE, "compilation du noteur en échec sur un tmpfs saturé")
        return True
    return False


def grader_build_failure(expired, code, against, diagnostic):
    """harness_build_failure, après avoir reconnu une saturation du tmpfs du noteur
    (note_grader_build_saturation) sur un échec qui ne serait sinon qu'un diagnostic. Une
    compilation expirée ou tuée est déjà « interrompu » (platform_aborted). Testée."""
    if not (expired or tool_killed(code, diagnostic)):
        note_grader_build_saturation(diagnostic)
    return harness_build_failure(expired, code, against, diagnostic)


def grading_incomplete(real_cases):
    """La notation des cas REELS est-elle incomplete pour une cause NON IMPUTABLE ? PURE (testee).

    Vrai SEULEMENT si un cas a subi une erreur interne du superviseur (notre code a leve en
    traitant le code soumis, cause « erreur »), ou si la plateforme l'a INTERROMPU sans verdict
    (cause « interrompu » : compilation du noteur ou outil expirés ou tués, cf.
    platform_aborted ; tmpfs du noteur saturé, cf. note_grader_fs_full).
    Execution-service en fait un 502 sur le chemin INTERNE, de cause « sans verdict » : la
    tentative est supprimee et l'etudiant resoumet, jusqu'au plafond de core, au-dela duquel elle
    est gardee « a revoir » (#116, S4).

    Un budget global epuise reste IMPUTABLE (note partielle), sans exception : dans le conteneur,
    l'attente d'une place a deja eu lieu avant le demarrage, et le budget ne mesure que les
    compilations et les executions. Une solution correcte mais lente, ou une question a
    beaucoup de cas, l'epuise donc de facon REPRODUCTIBLE — en faire un 502 rendait la question
    impossible a noter et bloquait une place a chaque renvoi. Un disque sature (cause « espace »)
    reste imputable aussi : c'est le code soumis qui ecrit."""
    return any(o.cause in ("erreur", "interrompu") for o in real_cases)


# Début de TOUT message d'échec de compilation du noteur (voir CaseOutcome.harness_build).
HARNESS_BUILD_ERROR = "Le harnais ne compile pas"
# Compilation du noteur EXPIRÉE ou TUÉE (temps limite, mémoire) : rien ne prouve que le harnais
# est faux. Préfixe distinct pour que deploy/check-compiled-harnesses.py ne ferme pas un quiz
# correct sur une machine chargée ; même drapeau harness_build (cause non concluante). « Tuée »
# au sens de tool_killed : par un signal, ou son processus de TRAVAIL tué sous un pilote qui, lui,
# survit et sort en 1.
HARNESS_BUILD_ABORTED = "Le harnais n'a pas fini de compiler"

# Signature, en ligne ENTIÈRE, d'un pilote de compilation dont le processus de travail a été tué
# par un signal (OOM du cgroup ou de l'hôte : les outils sont à oom_score_adj 500, et le plus
# gros processus est le travailleur, pas le pilote). gcc, g++ et `go build` SURVIVENT et sortent
# en 1, exactement comme pour un vrai diagnostic : `code < 0` ne les voyait pas. Relevé dans les
# images (travailleur tué par SIGKILL, puis par l'OOM d'un conteneur à 150 Mo) :
#   gcc: fatal error: Killed signal terminated program cc1        (aussi g++/cc1plus, gcc/as)
#   runtime: /usr/local/go/pkg/tool/linux_amd64/compile: signal: killed     (go build, sortie 1)
#   collect2: fatal error: ld terminated with signal 9 [Killed]   (éditeur de liens sous gcc)
#     = note: collect2: fatal error: ld terminated with signal 9 [Killed]
#                     (le même, sous rustc → cc → collect2 → ld : rustc sort en 1 et recopie le
#                      stderr du lieur derrière `  = note: ` ; relevé dans moodit-runner-rust)
# Quand c'est rustc lui-même, javac (la JVM) ou mcs (mono) qui est tué, `code < 0` suffit.
TOOL_KILLED = re.compile(
    r"^(?:gcc|g\+\+|cc|c\+\+): fatal error: Killed signal terminated program [\w+.-]+$"
    r"|^(?:[ \t]*= note: )?collect2: fatal error: [\w+.-]+ terminated with signal 9 \[Killed\]$"
    r"|^[\w./-]+: /\S+/pkg/tool/\w+/(?:compile|link|asm): signal: killed$", re.M)


def tool_killed(code, err_text):
    """L'outil a-t-il été TUÉ (et non : a-t-il rendu un diagnostic) ? FONCTION PURE (testée).

    Vrai si le code de sortie dit un signal, ou si le stderr porte la signature d'un pilote dont
    le travailleur a été tué (TOOL_KILLED). À n'employer QUE sur un stderr que le code soumis ne
    contrôle pas : la sonde des noms réservés (en-têtes et identifiants), le noteur (bouchons
    générés et harnais du prof). Le compilateur du CODE SOUMIS, lui, imprime ce que le code lui
    fait imprimer : `#line 1 "x"` puis `#pragma GCC error "\ngcc: fatal error: Killed signal
    terminated program cc1\ncompilation terminated."` reproduit la signature à la lettre (vérifié
    dans moodit-runner-c). Pour lui, cf. compile_student (compteur d'OOM du cgroup)."""
    return (code is not None and code < 0) or bool(TOOL_KILLED.search(err_text or ""))


def harness_build_failure(expired, code, against, diagnostic):
    """Message d'échec de compilation du NOTEUR. FONCTION PURE (testée).

    `diagnostic` : le stderr ENTIER du compilateur du noteur (tête et queue, cf. read_capped) ;
    le message n'en garde que 1 500 caractères. Une compilation expirée, ou TUÉE (tool_killed :
    par un signal, ou un processus qu'elle lance — cc1/cc1plus/as sous gcc/g++, compile sous go
    build, l'éditeur de liens sous collect2, y compris derrière le `= note:` de rustc ; liste
    exacte : TOOL_KILLED) n'est pas un diagnostic du
    compilateur : elle reçoit HARNESS_BUILD_ABORTED, jamais HARNESS_BUILD_ERROR. Le stderr du
    noteur ne vient pas du code soumis : la signature ne peut pas y être forgée.

    Les jetons sont caviardés AVANT la troncature : tronqué d'abord, un nonce coupé à la
    frontière des 1 500 caractères laissait jusqu'à 12 de ses chiffres, que redact_tokens (qui ne
    reconnaît que des jetons entiers) ne retirait plus. La jonction tête/queue de read_capped ne
    se pose pas ici : la tête relue fait OUTPUT_CAP // 2 octets, bien plus que les 1 500 gardés."""
    if expired or tool_killed(code, diagnostic):
        return (HARNESS_BUILD_ABORTED + " (temps limite de compilation dépassé ou compilateur "
                "arrêté) : rejouer la correction.")
    return HARNESS_BUILD_ERROR + " " + against + " :\n" + redact_tokens(diagnostic or "")[:1500]


# Début du message d'un OUTIL de la notation qui n'a pas abouti dans son délai (inventaire javap,
# sonde des noms réservés) : comme HARNESS_BUILD_ABORTED, rien n'y est imputable au code soumis.
TOOL_ABORTED = "Un outil de la notation n'a pas abouti"


class ToolAborted(Exception):
    """Un outil de la notation (pas le code soumis) n'a pas abouti dans son délai. Le message
    commence par TOOL_ABORTED ; execute_case en fait un cas interrompu (cf. platform_aborted)."""


def platform_aborted(detail):
    """Le cas a-t-il été INTERROMPU par la plateforme, sans verdict ? FONCTION PURE (testée).

    Compilation du NOTEUR expirée ou tuée (HARNESS_BUILD_ABORTED ; tuée au sens de tool_killed :
    par un signal, ou un processus qu'elle lance tué sous un pilote qui sort en 1 — cc1 sous
    gcc, compile sous go build, ld sous collect2 et rustc ; cf. TOOL_KILLED), outil de la notation
    expiré ou tué (TOOL_ABORTED) : le message vient de NOUS, en tête (un diagnostic du compilateur ne vient
    qu'après « Échec de compilation : »). Ce n'est pas une note : sur le chemin interne, le job
    est « incomplet » (cf. grading_incomplete) et la tentative est à reprendre — un 0 définitif
    ne pouvait être rejoué par personne. Le « Tester » du prof garde le message.

    Une interruption n'a PAS de note : elle doit donc être impossible à provoquer par le code
    soumis, sinon elle offre des essais gratuits (502, tentative rejouée jusqu'au plafond). Pire
    cas que le code soumis peut forcer sous les bornes, mesuré dans les images (1 CPU, 1 Go) :
      - compilation du NOTEUR : ses bouchons viennent de l'API soumise, bornée en entrées
        (MAX_RELAYED_ENTRIES), en paramètres (MAX_RELAYED_PARAMS) et en copies de champs
        (MAX_FIELD_COPIES) — pire noteur jusqu'à ~32 s (Go à cache froid, /box rempli ; ~16 s à
        vide) et 392 Mo (Rust), pour 90 s
        de délai et 1 Go ; hors bornes, refus noté avant toute compilation. Le harnais, lui,
        vient du prof ;
      - inventaire javap et javac du serveur RPC Java : bornés par le nombre de classes
        produites (JAVA_MAX_CLASSES) — 1,1 s et 2,1 s à 256 classes, pour 5 s et 90 s ;
      - sondes des noms réservés C/C++ : elles ne portent que les noms que le HARNAIS emploie,
        au plus C_PROBE_MAX + 2 compilations d'un fichier d'en-têtes (0,2 s chacune), pour 20 s ;
      - inventaires clang (C/C++) et go/types (Go) : la lecture du CODE SOUMIS (`--api`) n'est
        pas bornée par son texte — son EXPIRATION est donc un temps limite du cas
        (inventory_expired_message), pas une interruption ; la seconde lecture (`--discover`)
        porte le noteur, borné comme sa compilation (~1 s mesuré, pour 5 s).
    Ce qui reste (hôte surchargé, démon lent) est un vrai incident de plateforme."""
    return (detail or "").startswith((HARNESS_BUILD_ABORTED, TOOL_ABORTED))


def is_harness_build_failure(detail):
    """Le détail vient-il d'un échec de compilation du NOTEUR ? FONCTION PURE (testée)."""
    return (detail or "").startswith((HARNESS_BUILD_ERROR, HARNESS_BUILD_ABORTED))


def inconclusive(outcome):
    """L'échec de ce cas a-t-il une cause NON CONCLUANTE ? FONCTION PURE (testée).

    Temps limite dépassé ou mort par signal : on ne peut rien en déduire sur l'intention.
    Le verdict des canaris s'en sert pour ne pas accuser : un processus tué ou expiré ne dit
    rien de la chaîne de notation, et canary_verdict en concluait à tort qu'elle ne tranchait
    plus."""
    return (outcome.timed_out or outcome.killed or outcome.harness_build
            or outcome.cause == "interrompu")


# NONCE du verdict, un par cas (cas réels et canaris) : le noteur l'imprime sur SON stderr quand le harnais du prof
# renvoie vrai, et lui seul le connaît. `redact_tokens` l'efface des sorties rendues.
TOKENS = {}


def redact_tokens(detail):
    """Retire TOUT jeton du détail renvoyé à l'appelant. FONCTION PURE (testée).

    Le nonce n'est écrit QUE dans la source du noteur et sur son stderr (grader.err), que le
    verdict lit sans le recopier dans le détail. Le seul chemin réel par lequel il atteint un
    détail est le diagnostic de COMPILATION du noteur (harness_build_failure, relu sur cc.err ou
    nc.err) : javac, rustc ou gcc citent la ligne fautive, et c'est parfois celle qui imprime le
    nonce. Ce détail repart vers core (journaux, détail affiché au prof). Un nonce ne vaut que
    pour SON cas et SON conteneur, donc l'exposition est bornée — mais un secret de notation
    n'a rien à faire dans un message, et les détails pourraient un jour être montrés à
    l'étudiant."""
    if not detail:
        return detail
    cleaned = detail
    for token in TOKENS.values():
        if token:
            cleaned = cleaned.replace(token, "…")
    return cleaned


# Dossier de chaque cas, par INDEX : une COPIE au nom ALÉATOIRE (hide_case_dirs). Déposés par
# execution-service sous cases/<index>, les dossiers révélaient l'index au code soumis — son
# cwd, et `ls /box/cases` —, or HarnessProjects place toujours le canari « pass » en N et le
# « fail » en N+1 : au premier cas, le code soumis savait quel dossier était le canari « pass »
# et pouvait le geler SEUL (verdict « indetermines », jamais « incoherents »), rendant inutile
# le mélange de l'ordre d'exécution. Le NUMÉRO D'INODE du dossier le révélait aussi : copiés
# sur le tmpfs /box dans l'ordre du dossier déposé (wait_for_files), les cas y recevaient des
# inodes croissants, quatre par cas, et `(ino(".") - ino("/box/cases") - 1) / 4` donnait le
# rang de copie — l'index même sur xfs/btrfs. Un renommage garde l'inode ; la copie, faite dans
# un ordre TIRÉ AU SORT, en donne de nouveaux, dans un ordre sans rapport avec l'index.
CASE_DIRS = {}
CASES_ROOT_MODE = 0o711     # traversable, NON listable par l'UID étudiant


def case_dir_of(index):
    """Dossier du cas `index` : son nom aléatoire une fois hide_case_dirs passé (repli sur
    cases/<index> pour les appels hors job complet, tests unitaires)."""
    return CASE_DIRS.get(index) or os.path.join(BOX, "cases", str(index))


def copy_case_tree(source, target):
    """Copie l'arbre d'un cas (déposé par execution-service : dossiers et fichiers ordinaires)
    vers `target`, NEUF : nouveaux inodes, mêmes modes et propriétaires. Aucun lien n'est suivi
    — il n'y en a pas dans un job, et root ne doit pas en suivre un."""
    info = os.lstat(source)
    os.mkdir(target, 0o700)
    for entry in sorted(os.listdir(source)):
        path = os.path.join(source, entry)
        copy = os.path.join(target, entry)
        if os.path.islink(path):
            continue
        if os.path.isdir(path):
            copy_case_tree(path, copy)
        else:
            shutil.copy2(path, copy, follow_symlinks=False)
            entry_info = os.lstat(path)
            os.chown(copy, entry_info.st_uid, entry_info.st_gid, follow_symlinks=False)
    os.chown(target, info.st_uid, info.st_gid)
    os.chmod(target, stat.S_IMODE(info.st_mode))


def hide_case_dirs(cases):
    """Recrée chaque cases/<index> déposé par execution-service en cases/<jeton aléatoire>, par
    COPIE et dans un ordre TIRÉ AU SORT (random.SystemRandom), puis supprime l'original : les
    numéros d'inode des dossiers sont une permutation aléatoire des cas (cf. CASE_DIRS), là où un
    renommage gardait ceux de la copie d'arrivée, dans l'ordre des index. Garde la correspondance
    dans CASE_DIRS (superviseur seulement), et rend cases/ non listable (0711, root). Le cwd d'un
    cas ne révèle donc plus son index, ni par son nom, ni par son inode, et la liste des dossiers
    n'est plus lisible. Testée."""
    root = os.path.join(BOX, "cases")
    order = list(cases)
    random.SystemRandom().shuffle(order)
    for case in order:
        index = case["index"]
        hidden = os.path.join(root, secrets.token_hex(16))
        original = os.path.join(root, str(index))
        copy_case_tree(original, hidden)
        remove_tree(original)
        if os.path.lexists(original):
            # remove_tree ne lève jamais : un original resté en place (harnais non verrouillé,
            # nom = index) défairait tout ce qui précède. Panne de plateforme, sans verdict.
            raise OSError("dossier de cas d'origine non supprimé : %s" % original)
        CASE_DIRS[index] = hidden
    os.chown(root, 0, 0)
    os.chmod(root, CASES_ROOT_MODE)


def prep_run(case_dir, src):
    """Après compilation : sources ET caches de build verrouillés. Les sources du cas (harnais
    du prof, valeurs des canaris substituées) sont fermées à l'étudiant ; les caches de /box
    (gocache, dépôt cargo, target, HOME/TMP des outils root du cas) ne reçoivent plus rien du
    noteur — sa compilation, son cache et ses fichiers temporaires vivent sur son tmpfs
    (GRADER_PRIVATE) —, et sont verrouillés quand même, en défense en profondeur. Les artefacts à
    exécuter ne sont pas touchés ici : leurs appelants (finish_rpc_pair ; run_java_rpc pour les
    dossiers de classes) leur donnent propriétaire et mode juste AVANT (set_owner_mode,
    set_owner_mode_tree)."""
    lock_sources(src)
    for cache in (os.path.join(BOX, "gocache"), os.path.join(BOX, "cargo"),
                  os.path.join(case_dir, "target"), os.path.join(case_dir, "home_build"),
                  os.path.join(case_dir, "tmp_build")):
        if os.path.isdir(cache) and not os.path.islink(cache):
            lock_sources(cache)
    os.chmod(case_dir, 0o755)
    # Traversable seulement : listable, il révélait les dossiers des autres cas (cf. CASE_DIRS).
    os.chmod(os.path.join(BOX, "cases"), CASES_ROOT_MODE)
    student_dir(case_dir, "work")


def run_c(case_dir, env, timeout_s, case_index):
    """Notation d'un cas C : harnais booleen, deux programmes, deux UID."""
    # gnu17, comme le mode « Executer » : en ISO strict (-std=c17), M_PI ou strdup passaient
    # au bouton « Executer » et echouaient a la notation — meme code, deux verdicts.
    return run_c_rpc(case_dir, env, timeout_s, case_index, "gcc", "-std=gnu17", "c")


def run_cpp(case_dir, env, timeout_s, case_index):
    """Notation d'un cas C++ : harnais booleen, deux programmes, deux UID."""
    return run_c_rpc(case_dir, env, timeout_s, case_index, "g++", "-std=c++20", "cpp")


def harness_rpc_body(case_dir):
    """Corps du harnais BOOLÉEN d'un cas, ou None si aucun fichier marqué n'est présent.

    Le marqueur est posé par HarnessProjects. C'est la SEULE forme notée : un harnais au format
    framework est refusé en amont, par ExecutionService, et n'arrive jamais ici."""
    src = os.path.join(case_dir, "src")
    if not os.path.isdir(src):
        return None
    for ident in sorted(os.listdir(src)):
        fpath = os.path.join(src, ident)
        if not os.path.isfile(fpath):
            continue
        try:
            with open(fpath, "r", encoding="utf-8", errors="replace") as f:
                body_text = f.read()
        except OSError:
            continue
        if "__MOODIT_HARNAIS__" in body_text:
            return body_text.split("__MOODIT_HARNAIS__", 1)[1].lstrip("\n")
    return None


def run_java(case_dir, env, timeout_s, case_index):
    """Notation d'un cas Java : harnais booleen, deux programmes, deux UID."""
    return run_java_rpc(case_dir, env, timeout_s, case_index)


def run_csharp(case_dir, env, timeout_s, case_index):
    """Notation d'un cas C# : harnais booleen, deux programmes, deux UID."""
    return run_csharp_rpc(case_dir, env, timeout_s, case_index)


def run_go(case_dir, env, timeout_s, case_index):
    """Notation d'un cas Go : harnais booleen, deux programmes, deux UID."""
    return run_go_rpc(case_dir, env, timeout_s, case_index)


def run_rust(case_dir, env, timeout_s, case_index):
    """Notation d'un cas Rust : harnais booleen, deux programmes, deux UID."""
    return run_rust_rpc(case_dir, env, timeout_s, case_index)


# ──────────── NOTATION NON FALSIFIABLE DES COMPILÉS : RPC À DEUX PROCESSUS ────────────
#
# Le harnais du prof redevient un CORPS QUI RENVOIE UN BOOLÉEN (la forme d'avant #116). Ce qui
# change, c'est qu'il n'est plus compilé avec le code de l'étudiant : il vit dans un PROCESSUS
# DISTINCT, sous un UID DISTINCT, avec le nonce. Le code noté ne peut donc ni le lire, ni le
# modifier, ni forger le verdict — il n'habite pas le processus qui le rend.
#
# C'est la propriété que les langages INTERPRÉTÉS tiennent déjà (cf. CodeAssembler : noteur +
# serveur étudiant, nonce dans le noteur), transposée aux compilés. Les cinq attaques trouvées en
# revue — lecture d'un artefact, détournement d'un flux, interposition de printf, dup2,
# /proc/self/mem — deviennent SANS OBJET : il n'y a plus aucun secret dans le processus de
# l'étudiant. Elles ne sont plus « détectées », elles sont impossibles.
#
# Les bouchons d'appel exigent des SIGNATURES. On ne les devine pas et le prof n'a rien à
# déclarer : on compile le code étudiant SEUL, puis on lit ses signatures avec javap.

# `static` suffit, la visibilite n est PAS exigee : `static int doubler(int n)` — sans `public` —
# est du Java normal, surtout dans un exercice a une seule classe, et le refuser mettait en echec
# une soumission correcte. Le serveur invoque par reflexion (setAccessible), et le bouchon du
# noteur est une classe separee qui declare la methode publique de son cote.
PACKAGE_JAVA = re.compile(r"^[ \t]*package\s+[\w.]+\s*;", re.M)


# Types SIMPLES Java, à codec typé (valeur nue, chaîne en hexadécimal). Les autres types
# transportables — objets du code soumis, variables de type, Object, encadrés — voyagent
# étiquetés (cf. java_transportable) ; hors de ceux-là (tableau, collection), la méthode n'est
# pas proxifiée et le harnais qui l'appelle ne compile pas : message au prof, jamais un faux verdict.
JSON_TYPES = {"int": "Integer", "long": "Long", "double": "Double", "boolean": "Boolean",
              "java.lang.String": "String"}

# Nom de la méthode RPC du noteur par type de retour. `long`, `double` et `boolean` sont des MOTS
# RÉSERVÉS Java : dériver le nom du type (`JSON_TYPES[t].lower()`) produisait `MooditRpc.double(…)`,
# que javac refuse — seuls `int` et `String` compilaient. Le runtime les nomme donc avec un
# souligné final, et cette table est la seule source de vérité (statique et méthode d'instance).
JAVA_RPC_FN = {"Integer": "integer", "Long": "long_", "Double": "double_",
               "Boolean": "boolean_", "String": "string"}


def rpc_name(ident, types):
    """Nom porte sur le fil RPC Java et C# : `f(int,double)`. PURE (testee).

    Le nom et l'arite seuls ne choisissaient pas une surcharge : avec `f(int)` et `f(double)`
    dans le code soumis, le serveur prenait la premiere de meme arite (ordre non specifie
    par la reflexion), et une reponse juste pouvait etre notee fausse, pas toujours de la
    meme facon. Le serveur compare maintenant la liste des types, comme `c_dispatch_key`."""
    return "%s(%s)" % (ident, ",".join(types))


def java_listed_class(binary_name):
    """Vrai si la classe compilée entre dans l'inventaire javap (bouchons, serveur). PURE (testée).

    Nommable (java_nameable_class), et sans segment `Moodit*` à AUCUN niveau : une imbriquée
    `Solution.MooditRpc` masquait, dans la classe principale du bouchon, le runtime du noteur
    (« cannot find symbol », 0 sur une réponse juste, revue #246)."""
    return (java_nameable_class(binary_name)
            and not any(part.startswith("Moodit") for part in binary_name.split("$")))


def java_nameable_class(binary_name):
    """Vrai si la classe compilee peut etre NOMMEE dans du source Java. PURE (testee).

    Une classe anonyme (`Solution$1`) ou locale (`Solution$1Aide`) a un segment qui commence
    par un chiffre : son bouchon (`class 1 { ... }`) n'etait pas du Java valide, le noteur ne
    compilait plus, et une reponse juste etait notee 0 -- pour un `new Comparator<>() { ... }`,
    idiome courant. Le harnais ne peut de toute facon pas ecrire ces classes."""
    return all(part.isidentifier() for part in (binary_name or "").split("$"))


# ───────────── Java : lecture fine de javap (génériques, objets, void, hiérarchie) ─────────────
# Décision #116 : le bouchon reproduit la POO du code soumis — hiérarchie (`Forme f = new
# Carre(2)`), génériques (`Boite<Integer>`), méthodes `void`, objets passés et rendus — au lieu de
# n'en relayer que les signatures à types simples. Une valeur qui n'est pas un type simple voyage
# ÉTIQUETÉE (cf. java_grader_source) : objet du code soumis par sa poignée, entier, chaîne…

# Types « dynamiques » : leur valeur voyage avec son étiquette (la classe réelle choisit le codec).
JAVA_DYNAMIC_TYPES = frozenset(("java.lang.Object", "java.lang.Integer", "java.lang.Long",
                                "java.lang.Double", "java.lang.Boolean"))
JAVA_MEMBER_MODIFIERS = frozenset(("public", "protected", "private", "static", "final",
                                   "synchronized", "native", "strictfp", "abstract", "default",
                                   "transient", "volatile"))
# Méthodes jamais relayées : `finalize` serait appelée par le ramasse-miettes du NOTEUR, depuis un
# autre fil, au milieu d'un échange (deux requêtes entremêlées sur le même tube).
JAVA_UNRELAYED = frozenset(("finalize",))


def java_split_top(text, sep=","):
    """Découpe `text` sur `sep` HORS des chevrons (`Map<K, V>, int`). PURE (testée)."""
    parts, depth, current = [], 0, []
    for ch in text or "":
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth -= 1
        if ch == sep and depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    if "".join(current).strip():
        parts.append("".join(current).strip())
    return parts


def java_leading_generic(text):
    """`<T extends X<T>> reste` → (`<T extends X<T>>`, `reste`) ; sans chevron → ("", texte)."""
    text = (text or "").lstrip()
    if not text.startswith("<"):
        return "", text
    depth = 0
    for i, ch in enumerate(text):
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth -= 1
            if depth == 0:
                return text[:i + 1], text[i + 1:].lstrip()
    return "", text


def java_type_vars(tparams):
    """`<T extends java.lang.Comparable<T>, U>` → {"T": "java.lang.Comparable<T>", "U": None}.
    FONCTION PURE (testée). La borne est la PREMIÈRE (`T extends A & B` : A), celle de l'effacement."""
    found = {}
    inner = (tparams or "").strip()
    if not inner.startswith("<"):
        return found
    for part in java_split_top(inner[1:-1]):
        m = re.match(r"([\w$]+)(?:\s+extends\s+(.+))?$", part.strip())
        if m:
            bound = java_split_top(m.group(2), "&")[0] if m.group(2) else None
            found[m.group(1)] = bound
    return found


def java_type_base(t):
    """Type sans ses arguments génériques : `Boite<T>` → `Boite`. PURE."""
    return (t or "").split("<", 1)[0].strip()


def java_source_type(t):
    """Forme SOURCE d'un type javap (`Solution$Noeud<T>` → `Solution.Noeud<T>`). PURE."""
    return (t or "").replace("$", ".")


def java_erasure(t, tvars):
    """Effacement d'un type javap, nom BINAIRE (celui que la réflexion du serveur compare). PURE.
    Variable de type → effacement de sa borne, ou java.lang.Object."""
    base, seen = java_type_base(t), set()
    while base in tvars and base not in seen:
        seen.add(base)
        bound = tvars[base]
        if not bound:
            return "java.lang.Object"
        base = java_type_base(bound)
    return "java.lang.Object" if base in seen else base


def java_erased_signature(sig, class_tvars=None):
    """(nom, types EFFACÉS) d'une signature (ret, nom, types) du modèle, le critère de javac
    pour « name clash » : variables de la classe (`class_tvars`, aucune pour un statique) et
    celles de la méthode, lues en tête de `ret` (`<U extends X> int`). PURE (testée)."""
    ret, name, types = sig
    scope = dict(class_tvars or {})
    ret = (ret or "").strip()
    if ret.startswith("<"):
        depth = 0
        for i, ch in enumerate(ret):
            depth += (ch == "<") - (ch == ">")
            if depth == 0:
                scope.update(java_type_vars(ret[:i + 1]))
                break
    return (name, tuple(java_erasure(t.replace("...", "").replace("[]", ""), scope)
                        + "[]" * (t.count("[]") + t.count("...")) for t in types))


def java_member(line):
    """Ligne membre de `javap -p` → dict(mods, tparams, ret, name, params), ou None (champ,
    initialiseur, en-tête). `ret` vaut None pour un constructeur. FONCTION PURE (testée)."""
    m = re.match(r"^[ \t]+(.*?)\s*;\s*$", line or "")
    if not m:
        return None
    text = re.sub(r"\)\s+throws\s+[^()]*$", ")", m.group(1).strip())
    mods = []
    while True:
        word = re.match(r"([a-z]+)\s+", text)
        if not word or word.group(1) not in JAVA_MEMBER_MODIFIERS:
            break
        mods.append(word.group(1))
        text = text[word.end():]
    tparams, text = java_leading_generic(text)
    paren = text.find("(")
    if paren <= 0 or not text.endswith(")"):
        return None
    head, params = text[:paren].strip(), text[paren + 1:-1]
    named = re.match(r"^(.*?)\s*([\w$]+)$", head)
    if not named:
        return None
    ret = named.group(1).strip() or None
    return {"mods": set(mods), "tparams": tparams, "ret": ret, "name": named.group(2),
            "params": java_split_top(params)}


def java_field(line):
    """Ligne CHAMP de `javap -p` → dict(mods, type, name), ou None. FONCTION PURE (testée)."""
    m = re.match(r"^[ \t]+([^(){};=]*?)\s*;\s*$", line or "")
    if not m:
        return None
    text, mods = m.group(1).strip(), []
    while True:
        word = re.match(r"([a-z]+)\s+", text)
        if not word or word.group(1) not in JAVA_MEMBER_MODIFIERS:
            break
        mods.append(word.group(1))
        text = text[word.end():]
    named = re.match(r"^(.+?)\s+([\w$]+)$", text)
    if not named or "$" in named.group(2):
        return None
    return {"mods": set(mods), "type": named.group(1).strip(), "name": named.group(2)}


def java_header(javap_output):
    """En-tête d'un bloc javap → dict(kind, binary, abstract, tparams, extends, implements), ou
    None. `extends` : la classe mère (texte javap, génériques compris) ; `implements` : les
    interfaces (d'une INTERFACE : celles qu'elle étend). FONCTION PURE (testée)."""
    for line in (javap_output or "").splitlines():
        if not line.strip() or line.startswith("Compiled from"):
            continue
        m = re.match(r"^((?:[a-z]+\s+)*)(class|interface)\s+([\w.$]+)(.*?)\{\s*$", line)
        if not m:
            return None
        mods, kind, binary = m.group(1).split(), m.group(2), m.group(3)
        tparams, rest = java_leading_generic(m.group(4))
        clauses = java_header_clauses(rest)
        if kind == "class":
            extends = clauses.get("extends") or None
            implements = java_split_top(clauses.get("implements", ""))
        else:
            extends = None
            implements = java_split_top(clauses.get("extends", ""))
        return {"kind": kind, "binary": binary, "abstract": "abstract" in mods,
                "tparams": tparams, "extends": extends, "implements": implements}
    return None


def java_header_clauses(rest):
    """` extends Base<A, B> implements X, Y` → {"extends": "Base<A, B>", "implements": "X, Y"}.
    Les mots-clés ne comptent que HORS des chevrons (`<T extends X>` n'en est pas un). PURE."""
    masked, depth = [], 0
    for ch in rest or "":
        if ch == "<":
            depth += 1
        masked.append(ch if depth == 0 else "#")
        if ch == ">":
            depth -= 1
    masked = "".join(masked)
    found = [(m.start(), m.end(), m.group(1))
             for m in re.finditer(r"(?<![\w$])(extends|implements)(?![\w$])", masked)]
    clauses = {}
    for i, (start, end, word) in enumerate(found):
        stop = found[i + 1][0] if i + 1 < len(found) else len(rest)
        clauses[word] = rest[end:stop].strip()
    return clauses


def java_type_names(t):
    """Noms de types cités par un type javap (`Boite<Solution$Noeud<T>>` → Boite, Solution$Noeud,
    T). PURE."""
    return re.findall(r"[A-Za-z_$][\w$.]*", t or "")


def java_transportable(t, tvars, known, students=frozenset(), returning=False):
    """Genre de fil d'un type javap : "prim" (int, long, double, boolean), "chaine", "void" (retour
    seulement), "objet" (étiqueté : variable de type, Object, type encadré, type du code soumis
    BOUCHONNÉ, `known`), ou None (non transportable : tableau, collection…). FONCTION PURE (testée).

    Un type du code soumis non bouchonné (`students` moins `known`), même en argument générique,
    écarte la signature : son nom désignerait dans le noteur une autre classe, ou aucune."""
    if t in JSON_TYPES:
        return "chaine" if t == "java.lang.String" else "prim"
    if t == "void":
        return "void" if returning else None
    if not t or "[" in t or "..." in t:
        return None
    names = java_type_names(t)
    if any(n in students and n not in known for n in names):
        return None
    base = java_type_base(t)
    if base in tvars or base in JAVA_DYNAMIC_TYPES:
        return "objet" if base == t or base in known else None
    if base in known:
        return "objet"
    return None


def java_bridge_slots(src, entries, by_binary, memo=None):
    """(nom, arité) des méthodes qu'un pont à paramètres effacés peut redéfinir dans `src` :
    celles d'un ANCÊTRE du code soumis dont un paramètre est une variable de type (ni static
    ni private : une méthode privée n'est pas redéfinie, javac n'y met aucun pont), et celles
    des interfaces génériques connues du JDK (`compareTo`, `compare`). None : un supertype
    générique INCONNU du JDK (`Function<A, B>`, `AbstractList<E>`) — tout peut être ponté,
    règle large. FONCTION PURE (testée).

    `memo` (partagé entre les classes d'une même API) : chaque bloc javap est lu UNE fois, et
    l'union d'un ancêtre calculée une fois — linéaire en la taille de l'API ; sans lui, une
    longue chaîne d'héritage relisait tous ses ancêtres pour chaque classe (quadratique, avant
    même les bornes de la hiérarchie)."""
    memo = {"own": {}, "all": {}} if memo is None else memo
    if src in memo["all"]:
        return memo["all"][src]
    memo["all"][src] = set()            # cycle (impossible en Java valide) : rien de plus
    header, _block = entries[src]
    out = set()
    for clause in ([header["extends"]] if header["extends"] else []) + list(header["implements"]):
        base = java_type_base(clause)
        if base in by_binary:
            parent = by_binary[base]
            if parent not in memo["own"]:
                p_header, p_block = entries[parent]
                tvars = java_type_vars(p_header["tparams"])
                own_slots = set()
                for line in p_block.splitlines()[1:]:
                    member = java_member(line)
                    if member is None or "static" in member["mods"] or "private" in member["mods"]:
                        continue
                    own = dict(tvars)
                    own.update(java_type_vars(member["tparams"]))
                    if any(p.rstrip("[]. ") in own for p in member["params"]):
                        own_slots.add((member["name"], len(member["params"])))
                memo["own"][parent] = own_slots
            above = java_bridge_slots(parent, entries, by_binary, memo)
            if above is None:
                memo["all"][src] = None
                return None
            out |= memo["own"][parent] | above
        elif "<" in clause and base != "java.lang.Enum":
            if base not in JAVA_KEPT_INTERFACES:
                memo["all"][src] = None
                return None
            out |= {(name, n) for _ret, name, n in JAVA_KEPT_INTERFACES[base]}
    memo["all"][src] = out
    return out


def java_drop_bridges(methods, general=frozenset(("java.lang.Object",)), erased=True):
    """Méthodes d'une classe sans les PONTS que javac ajoute (`compareTo(java.lang.Object)` à côté
    de `compareTo(Base)`, `Forme copie()` à côté de `Carre copie()`). FONCTION PURE (testée).

    javap ne les distingue pas (il faudrait `-v`, dix-sept fois plus volumineux). Or un pont
    recopié dans le bouchon heurte la méthode qu'il ponte (« name clash: same erasure »), et le
    noteur ne compilait plus. javac les ajoute APRÈS les méthodes réelles : est écartée une
    méthode qui suit une autre de même nom et de même arité dont elle ne diffère que par des
    paramètres EFFACÉS (`general` : java.lang.Object et l'effacement des bornes des variables de
    type du code soumis), ou par le seul type de retour (objet, covariant). Une vraie surcharge
    `f(Forme)` puis `f(Carre)` reste : `Carre` n'est l'effacement d'aucune borne.

    `erased` : ensemble de (nom, arité) pontables (java_bridge_slots), ou un booléen pour toutes
    ou aucune. Hors de cet ensemble (classe sans parent générique) : seuls les ponts à MÊMES
    paramètres, qui ne diffèrent que par le retour, sont écartés — `Point clone()` covariant a son pont `Object clone()` même
    sans parent (clone est une méthode d'Object), et deux méthodes ne peuvent pas différer par le
    seul retour dans un source Java ; `f(Integer)` puis `f(Object)` y est une vraie surcharge."""
    kept = []
    for method in methods:
        ret, name, types = method[0], method[1], method[2]
        bridge = False
        for other in kept:
            if other[1] != name or len(other[2]) != len(types):
                continue
            same_params = list(other[2]) == list(types)
            if same_params and other[0] == ret:
                continue
            allowed = erased if isinstance(erased, bool) else (name, len(types)) in erased
            if not allowed and not same_params:
                continue
            if all(a == b or (a in general and b not in JAVA_PRIMITIVE_TYPES)
                   for a, b in zip(types, other[2])) and (
                    not same_params or (ret not in JAVA_PRIMITIVE_TYPES
                                        and other[0] not in JAVA_PRIMITIVE_TYPES)):
                bridge = True
                break
        if not bridge:
            kept.append(method)
    return kept


JAVA_PRIMITIVE_TYPES = frozenset(("int", "long", "double", "boolean", "void", "char", "short",
                                  "byte", "float"))
# Méthodes d'Object qu'aucune statique ne peut masquer dans un bouchon (qui hérite de MooditObjet) :
# une statique `int hashCode()` d'une classe d'aide, aplatie dans la principale, ne compilait pas.
JAVA_OBJECT_KEYS = frozenset((("hashCode", ()), ("toString", ()), ("equals", ("java.lang.Object",)),
                              ("getClass", ()), ("notify", ()), ("notifyAll", ()), ("wait", ()),
                              ("wait", ("long",)), ("wait", ("long", "int")), ("clone", ()),
                              ("finalize", ())))
# Interfaces du JDK qu'un bouchon peut garder : leurs méthodes abstraites, une fois relayées,
# suffisent (`Collections.sort` sur une liste de bouchons `Comparable`, `try (Ressource r = …)`).
# Valeur : (retour, nom, nombre de paramètres de type « argument générique »).
JAVA_KEPT_INTERFACES = {
    "java.lang.Comparable": [("int", "compareTo", 1)],
    "java.util.Comparator": [("int", "compare", 2)],
    "java.lang.Runnable": [("void", "run", 0)],
    "java.lang.AutoCloseable": [("void", "close", 0)],
    "java.io.Closeable": [("void", "close", 0)],
    "java.lang.Cloneable": [],
    "java.io.Serializable": [],
}


def java_substitute(text, mapping):
    """Remplace les variables de type (mots entiers) d'un type javap. PURE (testée)."""
    if not mapping or not text:
        return text
    return re.sub(r"(?<![\w$.])([A-Za-z_$][\w$]*)(?![\w$])",
                  lambda m: mapping.get(m.group(1), m.group(1)), text)


def java_split_ret(ret):
    """`<U> U` → ("<U>", "U") ; `int` → ("", "int"). PURE."""
    return java_leading_generic(ret)


def java_parent_mapping(parent_header, clause):
    """Variables de type d'une mère → arguments de la clause `extends Mere<A, B>` (ou leur
    effacement pour une clause brute). PURE (testée)."""
    names = list(java_type_vars(parent_header["tparams"]))
    if not names:
        return {}
    args = clause.split("<", 1)
    if len(args) == 2 and args[1].endswith(">"):
        values = java_split_top(args[1][:-1])
        if len(values) == len(names):
            return dict(zip(names, values))
    tvars = java_type_vars(parent_header["tparams"])
    return {n: java_erasure(n, tvars) for n in names}


# Mots du harnais qui interrogent ce que le BOUCHON ne reproduit pas : sa classe (`getClass()`,
# `X.class`, réflexion : champs, modificateurs, `final`), l'exécution concurrente (les appels
# relayés sont sérialisés : une course ne se produit jamais), `instanceof` sur un objet d'une
# classe locale ou anonyme (un seul bouchon, le plus proche). Réussites contre-vérifiées.
JAVA_SEMANTIC_TRIGGERS = ("getClass", "class", "Class", "forName", "reflect", "Modifier",
                          "Thread", "Executor", "Executors", "ExecutorService", "parallel",
                          "parallelStream", "CompletableFuture", "ForkJoinPool", "instanceof",
                          # Flux redirigés par le harnais : l'affichage du code soumis passe
                          # par le serveur, pas par le flux du harnais.
                          "setOut", "setIn", "setErr")
JAVA_SEALED_DECL = re.compile(
    r"(?<!-)\bsealed\s+(?:(?:public|protected|private|static|abstract|strictfp)\s+)*(?:class|interface)\s+(\w+)")
JAVA_PRIVATE_NESTED = re.compile(
    r"\bprivate\s+(?:(?:static|final|abstract|sealed|non-sealed|strictfp)\s+)*"
    r"(?:class|interface|record|enum)\s+(\w+)")
# Sous-classe ANONYME d'un bouchon dans le harnais (`new Source(5) { … }` : l'objet créé chez
# le code soumis est de la classe de base, il ne voit pas les redéfinitions), motif de type dans
# un `switch` (`case Marque m ->` : un objet d'une classe locale n'a qu'un bouchon) — réussites
# contre-vérifiées. Sur le harnais blanchi.
JAVA_SEMANTIC_PATTERNS = re.compile(
    r"\bnew\s+[\w.]+\s*(?:<[^;{}()]*>)?\s*\([^;{}]*\)\s*\{"
    r"|\bcase\s+(?:final\s+)?[A-Z][\w.]*\s*(?:<[^;{}()]*>)?\s*(?:\w+\s*)?(?:\(|->|:|\bwhen\b)")


def java_api_model(javap, klass, harness, report=None, sealed=frozenset()):
    """API ORIENTÉE OBJET du code soumis compilé, lue sur javap → (statiques aplaties de la
    principale, formes des bouchons, noms binaires bouchonnés, statiques de la principale).
    FONCTION PURE (testée). Lève SubmissionRefused (bornes de la hiérarchie).

    Chaque classe et interface nommable reçoit un bouchon qui REPRODUIT sa place dans la
    hiérarchie (`extends`/`implements`), ses paramètres de type, ses constructeurs, ses méthodes
    (`void` compris) et ses statiques ; une valeur d'un type du code soumis voyage par poignée.
    Une classe au nom d'un type de java.lang que le harnais n'emploie PAS n'a pas de bouchon : il
    masquerait, dans le paquet du noteur, le vrai type pour le runtime généré (`Long.toHexString`)
    — « Le harnais ne compile pas » sur une réponse juste qui déclare une `class Long` d'aide. Ses
    signatures, et celles qui la citent, ne sont pas relayées ; nommée par le harnais, elle est
    refusée en amont (java_shadowed_names)."""
    bare_harness = blank_code(harness or "")
    entries = collections.OrderedDict()
    for block in re.split(r"(?=^Compiled from )", javap or "", flags=re.M):
        header = java_header(block)
        if not header or not java_listed_class(header["binary"]):
            continue
        entries[java_source_type(header["binary"])] = (header, block)
    students = {h["binary"] for h, _ in entries.values()}
    dropped = {src for src in entries
               if src != klass and src.rsplit(".", 1)[-1] in JAVA_LANG_TYPES
               and not re.search(r"\b%s\b" % re.escape(src.rsplit(".", 1)[-1]), bare_harness)}
    known = {h["binary"] for src, (h, _) in entries.items() if src not in dropped}
    by_binary = {h["binary"]: src for src, (h, _) in entries.items()}

    # Effacements possibles d'un paramètre de PONT (cf. java_drop_bridges).
    general = {"java.lang.Object"}
    for header, block in entries.values():
        for found in [header["tparams"]] + [java_leading_generic(
                re.sub(r"^[ \t]+(?:[a-z]+\s+)*", "", line))[0] for line in block.splitlines()]:
            tvars = java_type_vars(found)
            general |= {java_erasure(n, tvars) for n in tvars}
    apis, own_statics, privates, headers, defaults_of = {}, {}, {}, {}, {}
    bridge_memo = {"own": {}, "all": {}}
    erased_keys = {}
    generic_keys = {}
    partial_names = set()
    foreign_super = set()
    dropped_names = collections.defaultdict(set)
    # Champs : `static final` transportables relayés (constantes d'énumération comprises, lues
    # au serveur à l'initialisation du bouchon) ; les autres (d'instance, statiques modifiables,
    # non transportables) n'ont pas de bouchon — noms rapportés (report["fields"]).
    sfields, unrelayed_fields, enum_constants = {}, set(), set()
    for src, (header, block) in entries.items():
        headers[src] = header
        tvars = java_type_vars(header["tparams"])
        simple = header["binary"].split("$")[-1]
        enum = (header["extends"] or "").startswith("java.lang.Enum")
        ctors, instance, statics, hidden = [], [], [], set()
        erased_keys[src] = {}
        generic_keys[src] = set()
        # Supertype hors code soumis (`extends ArrayList<Integer>`, enum : `Enum.compareTo`) :
        # ses méthodes manquent au bouchon, javac liait l'appel à une surcharge soumise moins
        # précise ou à une statique aplatie. Lignée rendue TRANSITIVE plus bas (descendantes,
        # interfaces) : réussites contre-vérifiées (report["foreign"]), pas d'aplatissement.
        if any(java_type_base(c) not in ("java.lang.Object", "java.lang.Record")
               and java_type_base(c) not in JAVA_KEPT_INTERFACES
               and java_type_base(c) not in by_binary
               for c in ([header["extends"]] if header["extends"] else []) + list(header["implements"])):
            foreign_super.add(src)
            partial_names.add(simple)
        defaults_of[src] = set()
        sfields[src] = []
        for line in block.splitlines()[1:]:
            member = java_member(line)
            field = java_field(line) if member is None else None
            if field is not None and "private" not in field["mods"]:
                ftype = field["type"]
                kind = java_transportable(ftype, {}, known, students)
                if enum and java_type_base(ftype) == header["binary"] \
                        and {"static", "final"} <= field["mods"]:
                    enum_constants.add(field["name"])
                if {"static", "final"} <= field["mods"] and kind in ("prim", "chaine", "objet"):
                    sfields[src].append((ftype, field["name"]))
                else:
                    unrelayed_fields.add(field["name"])
            if member is None:
                continue
            key = (member["name"], tuple(member["params"]))
            # Signature EFFACÉE (critère de javac pour « name clash » / « cannot override ») :
            # variables de la classe (pas pour un statique) et du membre.
            scope = {} if "static" in member["mods"] else dict(tvars)
            scope.update(java_type_vars(member["tparams"]))
            erased_keys[src][key] = (member["name"], tuple(
                java_erasure(p.replace("...", "").replace("[]", ""), scope)
                + "[]" * (p.count("[]") + p.count("..."))
                for p in member["params"]))
            if member["tparams"]:
                generic_keys[src].add(key)
            if "private" in member["mods"]:
                hidden.add(key)
                # Membre PRIVÉ relayé public par le bouchon : javac le voyait applicable dans le
                # harnais (`k(String)` privée à côté de `k(Object)`), le vrai Java non — réussite
                # contre-vérifiée si le harnais le nomme.
                partial_names.add(simple if member["ret"] is None else member["name"])
            if member["ret"] is None:
                if (member["name"].split("$")[-1] != simple and member["name"] != header["binary"]) \
                        or header["kind"] == "interface" or header["abstract"] or enum:
                    continue
                if all(java_transportable(t, tvars, known, students) in ("prim", "chaine", "objet")
                       for t in member["params"]):
                    ctors.append(list(member["params"]))
                elif "private" not in member["mods"]:
                    partial_names.add(simple)
                continue
            static = "static" in member["mods"]
            if member["name"] in ("main",) + tuple(JAVA_UNRELAYED):
                continue
            scope = {} if static else dict(tvars)
            scope.update(java_type_vars(member["tparams"]))
            if java_transportable(member["ret"], scope, known, students, returning=True) is None \
                    or any(java_transportable(t, scope, known, students) in (None, "void")
                           for t in member["params"]):
                # Surcharge NON relayée (`k(char)`, `k(Number)`, `k(CharSequence)`) : javac
                # choisit pour le harnais une autre surcharge du bouchon (élargissement,
                # sous-typage) et le serveur l'exécute — un code faux réussissait. Le nom est
                # rapporté (réussites contre-vérifiées) et bloque l'aplatissement d'un homonyme.
                if "private" not in member["mods"]:
                    partial_names.add(member["name"])
                    dropped_names[src].add(member["name"])
                continue
            ret = (member["tparams"] + " " + member["ret"]) if member["tparams"] else member["ret"]
            (statics if static else instance).append((ret, member["name"], list(member["params"])))
            # Méthode PRIVÉE d'instance d'une interface : elle a un corps, comme une méthode par
            # défaut — déclarée abstraite, les classes qui implémentent l'interface ne
            # compilaient plus au noteur (« does not override abstract method »).
            if "default" in member["mods"] or (header["kind"] == "interface" and not static
                                               and "private" in member["mods"]):
                defaults_of[src].add(key)
        # Pont à paramètres EFFACÉS : seulement pour redéfinir une méthode d'un ANCÊTRE dont un
        # paramètre est une variable de type (java_bridge_slots, par nom et arité). Sinon
        # `f(Integer)` suivie de `f(Object)` est une vraie surcharge — sans parent, avec
        # `implements Cloneable`, dans un record, une enum, sous une mère non générique ou à côté
        # du `compareTo` de `Comparable<P>` : écartée à tort, le harnais `f("x")` ne compilait
        # plus. Le pont de retour covariant reste écarté partout (`clone()`).
        slots = java_bridge_slots(src, entries, by_binary, bridge_memo)
        apis[src] = (ctors, java_drop_bridges(instance, general,
                                              erased=True if slots is None else slots))
        # Écartée comme pont à PARAMÈTRES différents : peut-être une vraie surcharge plus précise
        # (`poids(Forme)` après `poids(Figure)`, Forme bornant un `<T extends Forme>` ailleurs) —
        # javac liait alors le harnais à la surcharge gardée. Nom rapporté (contre-vérifié).
        kept_sigs = {(m[1], tuple(m[2])) for m in apis[src][1]}
        for m in instance:
            if (m[1], tuple(m[2])) not in kept_sigs:
                partial_names.add(m[1])
        own_statics[src] = dedupe_signatures(statics)
        privates[src] = hidden

    # Bornes de la hiérarchie (mêmes refus qu'avant), sur les parents du code soumis.
    parents_src = {}
    for src, header in headers.items():
        found = []
        if header["extends"] and java_type_base(header["extends"]) in by_binary:
            found.append(by_binary[java_type_base(header["extends"])])
        found += [by_binary[java_type_base(i)] for i in header["implements"]
                  if java_type_base(i) in by_binary]
        parents_src[src] = found
    inherit_instance_methods(apis, parents_src)

    def clause_ok(text):
        return all(n not in students or n in known for n in java_type_names(text))

    emitted = [src for src in entries if src not in dropped]
    emitted_set = set(emitted)

    def parent_links(src):
        """(source de la mère ou de l'interface, clause javap) des parents du code soumis."""
        header = headers[src]
        links = []
        if header["extends"] and java_type_base(header["extends"]) in by_binary:
            links.append((by_binary[java_type_base(header["extends"])], header["extends"]))
        for clause in header["implements"]:
            if java_type_base(clause) in by_binary:
                links.append((by_binary[java_type_base(clause)], clause))
        return links

    merged_cache = {}

    def merged(src, depth=0):
        """Méthodes d'instance VISIBLES (propres puis héritées, variables de type des mères
        remplacées par les arguments de la clause), clé (nom, types)."""
        if src in merged_cache:
            return merged_cache[src]
        merged_cache[src] = list(apis[src][1])          # garde contre un cycle
        result = list(apis[src][1])
        seen = {(m[1], tuple(m[2])) for m in result}
        for parent, clause in parent_links(src):
            if depth > MAX_ANCESTORS:
                break
            mapping = java_parent_mapping(headers[parent], clause)
            for ret, name, types in merged(parent, depth + 1):
                if (name, tuple(types)) in privates.get(parent, set()):
                    continue
                types = [java_substitute(t, mapping) for t in types]
                key = (name, tuple(types))
                if key not in seen:
                    seen.add(key)
                    result.append((java_substitute(ret, mapping), name, types))
        merged_cache[src] = result
        return result

    ancestor_memo = {}

    def ancestor_decls(src, depth=0, classes_only=False):
        """(signature effacée DÉCLARÉE, types substitués dans `src`) des méthodes d'instance non
        privées des ancêtres du code soumis : javac compare l'effacement de la DÉCLARATION
        (`k(T)` de `Base<T>` s'efface en `k(Object)`, même si `merged` le voit `k(Integer)`).
        `classes_only` : ancêtres CLASSES seulement, méthodes génériques exclues (les ponts de
        visibilité). Mémoïsé (un treillis d'interfaces en losange était exponentiel)."""
        memo_key = (src, classes_only)
        if memo_key in ancestor_memo:
            return ancestor_memo[memo_key]
        ancestor_memo[memo_key] = []                 # garde contre un cycle
        out = []
        if depth > MAX_ANCESTORS:
            return out
        for parent, clause in parent_links(src):
            if classes_only and headers[parent]["kind"] == "interface":
                continue
            mapping = java_parent_mapping(headers[parent], clause)
            statics_p = {(m[1], tuple(m[2])) for m in own_statics[parent]}
            for key, erased in erased_keys[parent].items():
                if key not in privates[parent] and key not in statics_p and not (
                        classes_only and key in generic_keys[parent]):
                    out.append((erased, [java_substitute(t, mapping) for t in key[1]]))
            for erased, types in ancestor_decls(parent, depth + 1, classes_only):
                out.append((erased, [java_substitute(t, mapping) for t in types]))
        ancestor_memo[memo_key] = out
        return out

    # Pont de VISIBILITÉ (`public class Solution extends Base<Integer>`, Base non publique) :
    # javac émet `public int k(java.lang.Object)` dans Solution, que javap affiche — recopié au
    # bouchon, il heurtait `k(T)` hérité (« name clash »), le noteur ne compilait pas. Retiré :
    # une méthode propre aux paramètres DÉJÀ effacés, de l'effacement d'une méthode d'ancêtre
    # dont les types substitués diffèrent (une vraie redéfinition `k(Object)` de `Base<Object>`
    # a les mêmes types, et reste).
    # Classes seulement (javac n'émet ce pont que pour une méthode héritée d'une CLASSE non
    # publique) : `Impl implements I` qui implémente `<U> k(U)` en `k(Object)`, ou `k(Boite<T>)`
    # en `k(Boite)` brut, est une vraie implémentation — retirée, le bouchon n'implémentait plus
    # l'interface et le noteur ne compilait plus.
    for src in entries:
        anc = ancestor_decls(src, classes_only=True)
        if not anc:
            continue
        kept = []
        for m in apis[src][1]:
            key = (m[1], tuple(m[2]))
            e = erased_keys[src].get(key)
            if (e is not None and key not in privates[src] and list(key[1]) == list(e[1])
                    and any(e == ae and list(key[1]) != at for ae, at in anc)):
                continue
            kept.append(m)
        apis[src] = (apis[src][0], kept)

    # Membres PRIVÉS d'une mère qu'une fille bouchonnée redéclare (sous une autre forme ou un
    # autre retour) : non hérités en Java, mais un bouchon public serait hérité par celui de la
    # fille — « cannot override », « static method cannot hide ». Retirés du bouchon de la mère.
    # Comparés par SIGNATURE EFFACÉE, le critère de javac : `private g(T)` de `Base<T>` contre
    # `g(Object)` de `E extends Base<Integer>`, `g(Boite<T>)` contre `g(Boite<String>)`,
    # `g(Object)` contre `g(T)` d'une fille générique — relayés publics, ils heurtaient la
    # fille (« name clash », « cannot override »), et le noteur ne compilait plus. Un
    # `private g(int)` contre `g(String)`, ou `g(T)` contre `g(String)`, reste : rien ne le
    # heurte, et le harnais peut l'appeler (le serveur passe par réflexion).
    descendants = collections.defaultdict(set)
    for src in entries:
        stack, seen_up = [p for p, _ in parent_links(src)], set()
        while stack:
            up = stack.pop()
            if up in seen_up:
                continue
            seen_up.add(up)
            descendants[up].add(src)
            stack.extend(p for p, _ in parent_links(up))
    # Plus ce que le descendant HÉRITE sans le redéclarer (méthode `default` ou abstraite d'une
    # interface : `class D extends Base implements I`, `I.h()` contre `private String h()` de
    # Base — « cannot implement »).
    declared_erased = {src: set(erased_keys[src].values())
                       | {java_erased_signature(m, java_type_vars(headers[src]["tparams"]))
                          for m in merged(src)}
                       | {ae for ae, _t in ancestor_decls(src)}
                       for src in entries}
    blocked = {src: {k for k in privates[src]
                     if any(erased_keys[src][k] in declared_erased[d] for d in descendants[src])}
               for src in entries}

    shapes = []
    subclassed = {by_binary[java_type_base(headers[s]["extends"])] for s in emitted
                  if headers[s]["extends"] and java_type_base(headers[s]["extends"]) in by_binary}
    for src in emitted:
        header = headers[src]
        tvars = java_type_vars(header["tparams"])
        tparams = java_source_type(header["tparams"]) if clause_ok(header["tparams"]) \
            else ("<%s>" % ", ".join(tvars) if tvars else "")
        visible = [m for m in merged(src) if (m[1], tuple(m[2])) not in blocked[src]]
        visible_keys = {(m[1], tuple(m[2])) for m in visible}
        extends, provided = None, set()
        implements = []
        for parent, clause in parent_links(src):
            if parent not in emitted_set:
                continue
            text = java_source_type(clause) if clause_ok(clause) else java_source_type(
                java_type_base(clause))
            mapping = java_parent_mapping(headers[parent], clause)
            provided |= {(m[1], tuple(java_substitute(t, mapping) for t in m[2]))
                         for m in merged(parent)
                         if (m[1], tuple(m[2])) not in blocked[parent]}
            if header["kind"] == "class" and headers[parent]["kind"] == "class":
                extends = text
            else:
                implements.append(text)
        extra = []
        for clause in header["implements"]:
            base = java_type_base(clause)
            if base not in JAVA_KEPT_INTERFACES or not clause_ok(clause):
                continue
            args = java_split_top(clause.split("<", 1)[1][:-1]) if "<" in clause else []
            needed = []
            for ret, name, count in JAVA_KEPT_INTERFACES[base]:
                arg = args[0] if args else "java.lang.Object"
                needed.append((ret, name, [arg] * count))
            if any(java_transportable(t, tvars, known, students) is None
                   for _r, _n, ts in needed for t in ts):
                continue
            if header["kind"] == "interface":
                extra += [m for m in needed if (m[1], tuple(m[2])) not in visible_keys]
            elif not all((m[1], tuple(m[2])) in visible_keys for m in needed):
                continue
            implements.append(java_source_type(clause))
        own = [m for m in apis[src][1] if (m[1], tuple(m[2])) not in blocked[src]]
        own_keys = {(m[1], tuple(m[2])) for m in own}
        if header["kind"] == "interface":
            methods = own + extra
        else:
            methods = own + [m for m in visible if (m[1], tuple(m[2])) not in own_keys
                             and (m[1], tuple(m[2])) not in provided]
        statics = [m for m in own_statics[src] if (m[1], tuple(m[2])) not in blocked[src]]
        if header["kind"] == "class" and extends is None:
            # Mère du code soumis sans bouchon : ses statiques sont recopiées (`D.util(2)`).
            chain = java_inherited_statics(
                {s: own_statics[s] for s in entries},
                {s: (by_binary.get(java_type_base(headers[s]["extends"] or ""))) for s in entries})
            statics = [m for m in chain.get(src, statics) if (m[1], tuple(m[2])) not in blocked[src]]
        abstract = header["kind"] == "interface" or header["abstract"]
        # `sealed … permits` (javap -p ne l'affiche pas : noms lus sur le source, `sealed`) :
        # reproduit, sinon un `switch` exhaustif du harnais sans `default` ne compilait plus.
        # Les bouchons permis sont `final`, scellés ou `non-sealed`, comme javac l'exige.
        is_sealed = src.split(".")[-1] in sealed
        permits = [c for c in emitted if any(p == src for p, _ in parent_links(c))] if is_sealed else []
        under_sealed = any(p.split(".")[-1] in sealed for p, _ in parent_links(src))
        # Sous-classe ANONYME du bouchon dans le harnais (`new Source(5) { … }`) : il ne peut
        # pas être `final` (le harnais compilait en vrai, pas au noteur).
        open_stub = src in subclassed or re.search(
            r"\bnew\s+(?:[\w.]+\.)?%s\s*(?:<[^;{}()]*>)?\s*\([^;{}]*\)\s*\{"
            % re.escape(src.split(".")[-1]), blank_code(harness)) is not None
        # Sous un parent scellé, tout bouchon ni scellé (avec permis) ni `final` est
        # `non-sealed` — interface, classe abstraite ou ouverte — comme javac l'exige.
        shape_sealed = is_sealed and bool(permits)
        shapes.append({
            "name": src, "kind": header["kind"], "abstract": header["abstract"],
            "sealed": shape_sealed, "permits": permits,
            "non_sealed": under_sealed and not shape_sealed and (
                header["kind"] == "interface" or header["abstract"] or open_stub),
            "final": not open_stub, "tparams": tparams, "tvars": tvars,
            "extends": extends, "implements": implements, "ctors": apis[src][0],
            "methods": methods, "statics": statics, "defaults": defaults_of[src],
            # Seulement ceux que le harnais NOMME : un `static final Object VERROU` non encodable
            # faisait échouer l'initialisation du bouchon, donc tous les appels de sa classe.
            "sfields": [f for f in sfields.get(src, []) if harness_mentions(harness, f[1])],
            "impl": (visible + extra) if abstract else None})
    main_statics = []
    for shape in shapes:
        if shape["name"] == klass:
            main_statics = list(shape["statics"])
            if shape["extends"]:
                parent = by_binary.get(java_type_base(headers[klass]["extends"]))
                chain = java_inherited_statics(
                    {s: own_statics[s] for s in entries},
                    {s: by_binary.get(java_type_base(headers[s]["extends"] or "")) for s in entries})
                main_statics = [m for m in chain.get(klass, main_statics)
                                if (m[1], tuple(m[2])) not in blocked[klass]]
    # Statiques de TOUTES les classes, aplaties dans la principale (principale d'abord, héritées
    # comprises : leur signature est celle que Java résout pour `Solution.util(3)`), sans celles
    # qui heurteraient une méthode d'instance visible de la principale ou une méthode d'Object.
    # Dédoublonnées par SIGNATURE EFFACÉE (principale d'abord) : `A.k(Object)` et
    # `B.<U>k(U)`, ou `k(Boite<String>)` et `k(Boite<Integer>)`, ont le même effacement — deux
    # bouchons dans la même classe, « name clash », le noteur ne compilait plus. Une statique
    # écartée reste appelable par le bouchon de sa propre classe.
    # Une statique d'une AUTRE classe dont le NOM est déjà celui d'une méthode de la principale
    # (statique propre ou héritée, méthode d'instance visible) n'est pas aplatie : surcharge plus
    # précise (`A.k(String)` à côté de `Solution.k(Object)`), javac la choisissait pour
    # `Solution.k("b")` et le serveur exécutait celle de A — un code faux RÉUSSISSAIT. Elle
    # reste appelable par le bouchon de sa classe (`A.k`).
    # Noms NON relayés compris (`Solution.k(CharSequence)` écartée : `A.k(String)` aplatie
    # était choisie par javac), de la principale et de ses ancêtres.
    # Lignée étrangère TRANSITIVE : toute classe dont un ancêtre soumis (classe ou interface)
    # sort du code soumis — `Pile extends Compteur extends ArrayList`, objet d'une fabrique.
    foreign_lineage = set(foreign_super)
    grew = True
    while grew:
        grew = False
        for src in entries:
            if src not in foreign_lineage and any(p in foreign_lineage for p, _ in parent_links(src)):
                foreign_lineage.add(src)
                grew = True
    lineage = set()
    if klass in entries:
        stack = [klass]
        while stack and len(lineage) <= MAX_ANCESTORS:
            cur = stack.pop()
            if cur not in lineage:
                lineage.add(cur)
                stack.extend(p for p, _ in parent_links(cur))
    main_names = {m[1] for m in main_statics} | (
        {m[1] for m in merged(klass)} if klass in entries else set()) | {
        n for src in lineage for n in dropped_names[src]}
    flat, seen_erased = [], set()
    for k, m in enumerate(dedupe_signatures(
            list(main_statics) + [m for src in emitted for m in own_statics[src]])):
        e = java_erased_signature(m)
        if e in seen_erased or (m not in main_statics and (
                m[1] in main_names or lineage & foreign_lineage)):
            continue
        seen_erased.add(e)
        flat.append(m)
    main_visible = ({java_erased_signature(m, java_type_vars(headers[klass]["tparams"]))
                     for m in merged(klass)} | {ae for ae, _t in ancestor_decls(klass)}
                    if klass in entries else set())
    method_list = [m for m in flat if java_erased_signature(m) not in main_visible
                   and (m[1], tuple(m[2])) not in JAVA_OBJECT_KEYS]
    stubbed = [headers[src]["binary"] for src in emitted]
    if report is not None:
        report["partial"] = sorted(partial_names)
        report["foreign"] = bool(foreign_lineage)
        report["fields"] = sorted(unrelayed_fields)
        report["enum_constants"] = sorted(enum_constants)
        report["enums"] = sorted(headers[s]["binary"].split("$")[-1] for s in entries
                                 if (headers[s]["extends"] or "").startswith("java.lang.Enum"))
        report["sfields"] = sorted({n for fs in sfields.values() for _, n in fs})
    return method_list, shapes, stubbed, main_statics


# Bornes de l'héritage (cf. inherit_instance_methods). Un code réel n'a que quelques niveaux et
# au plus quelques centaines de méthodes héritées ; sans héritage, la borne n'est jamais en jeu.
MAX_ANCESTORS = 64
MAX_INHERITED_METHODS = 10_000


def inherit_instance_methods(apis, parents, hiding=None, inherited=0):
    """Ajoute à chaque classe les méthodes d'instance HÉRITÉES d'une classe du code soumis.
    FONCTION PURE (testée).

    `apis` : nom → (constructeurs, méthodes d'instance) ; `parents` : nom → classe mère, liste
    de parents (classe mère puis interfaces, en Java), ou None. Les ancêtres sont parcourus en
    largeur, la classe mère d'abord. Rend un nouveau dict nom → méthodes d'instance, celles de la classe d'abord, puis
    celles de ses ancêtres qu'elle ne redéfinit pas (même nom, mêmes types). Sans cela, le
    bouchon ne portait que les méthodes DÉCLARÉES : `new Carre(3).aire()` avec un `aire()`
    hérité de `Forme` ne compilait pas, et l'étudiant qui hérite — l'esprit d'un exercice
    d'héritage — recevait 0, quand la solution du prof, qui redéfinissait, passait. Une chaîne
    circulaire (impossible en Java compilé) s'arrête au premier nom déjà vu.

    `hiding` (C++) : classe → noms de méthodes qu'elle DÉCLARE, toutes sections et tous types
    confondus. En C++, déclarer `aire(int)` dans `Carre` masque TOUTES les surcharges `aire` de
    `Forme` : hériter `aire()` quand même faisait générer au serveur un appel qui ne compile pas
    (« Échec de compilation » sur une réponse juste). Java et C# résolvent les surcharges en
    remontant la hiérarchie : pas de masquage par nom (None).

    Bornes (SubmissionRefused) : au plus MAX_ANCESTORS ancêtres du code soumis par classe, et
    au plus MAX_INHERITED_METHODS méthodes héritées en tout. Chaque classe recopie celles de
    tous ses ancêtres : une chaîne de K classes en donnait ~K²/2 — 2 007 classes C++ (101 Ko)
    faisaient 2 millions de méthodes et un serveur de près d'un Go, construits dans le
    superviseur avant toute compilation (502 sans verdict). Le parcours s'arrête dès qu'une
    borne est franchie, avant d'avoir construit le reste. Elles ne dépendent que des classes
    soumises : canaris et cas réels sont refusés ensemble.

    `inherited` : méthodes déjà ajoutées par ailleurs et imputées au même budget (C++ : celles
    qu'amènent les `using Base::nom;`, cf. cpp_resolve_usings)."""
    # Parents normalisés UNE fois, sans doublon : relus à chaque visite, des parents répétés
    # (un type embarqué 19 000 fois) étaient reparcourus pour chaque classe qui en hérite.
    unique_parents = {}
    for child, found in parents.items():
        if found is not None:
            unique_parents[child] = list(dict.fromkeys([found] if isinstance(found, str)
                                                       else found))

    def parents_of(name):
        return unique_parents.get(name, [])

    merged = {}
    for name, (_ctors, own) in apis.items():
        methods = list(own)
        seen = {(m[1], tuple(m[2])) for m in methods}
        hidden = set(hiding.get(name, ())) if hiding is not None else set()
        visited = {name}
        queue = collections.deque(parents_of(name))
        while queue:
            ancestor = queue.popleft()
            if ancestor not in apis or ancestor in visited:
                continue
            visited.add(ancestor)
            if len(visited) - 1 > MAX_ANCESTORS:
                raise SubmissionRefused(
                    "Hiérarchie trop profonde pour la notation : « %s » hérite de plus de %d "
                    "classes, structures ou interfaces du code soumis. Réduisez la profondeur "
                    "d'héritage." % (name, MAX_ANCESTORS))
            for method in apis[ancestor][1]:
                key = (method[1], tuple(method[2]))
                if key not in seen and method[1] not in hidden:
                    seen.add(key)
                    methods.append(method)
                    inherited += 1
                    if inherited > MAX_INHERITED_METHODS:
                        raise SubmissionRefused(
                            "Hiérarchie trop étendue pour la notation : l'héritage donne plus de "
                            "%d méthodes héritées à relayer, toutes classes confondues. Réduisez "
                            "la profondeur d'héritage ou le nombre de méthodes des classes de "
                            "base." % MAX_INHERITED_METHODS)
            if hiding is not None:
                hidden |= set(hiding.get(ancestor, ()))
            queue.extend(parents_of(ancestor))
        merged[name] = methods
    return merged


def java_inherited_statics(own_statics, superclasses):
    """Statiques de chaque classe, les siennes puis celles de ses classes MÈRES du code soumis
    qu'elle ne redéclare pas (même nom, mêmes types). FONCTION PURE (testée).

    `own_statics` : classe → ses statiques ; `superclasses` : classe → sa classe mère ou None.
    En Java, `D.util(2)` appelle la statique `util` de `Base` quand `D extends Base` ; celles
    d'une INTERFACE ne s'héritent pas (`I.f()` seulement) et ne sont donc pas suivies. Mêmes
    bornes que inherit_instance_methods (SubmissionRefused) : au plus MAX_ANCESTORS classes
    mères par classe, au plus MAX_INHERITED_METHODS statiques héritées en tout."""
    result = {}
    inherited = 0
    for name, own in own_statics.items():
        methods = list(own)
        seen = {(m[1], tuple(m[2])) for m in methods}
        visited = {name}
        current = superclasses.get(name)
        while current in own_statics and current not in visited:
            visited.add(current)
            if len(visited) - 1 > MAX_ANCESTORS:
                raise SubmissionRefused(
                    "Hiérarchie trop profonde pour la notation : « %s » hérite de plus de %d "
                    "classes du code soumis. Réduisez la profondeur d'héritage."
                    % (name, MAX_ANCESTORS))
            for method in own_statics[current]:
                key = (method[1], tuple(method[2]))
                if key not in seen:
                    seen.add(key)
                    methods.append(method)
                    inherited += 1
                    if inherited > MAX_INHERITED_METHODS:
                        raise SubmissionRefused(
                            "Hiérarchie trop étendue pour la notation : l'héritage donne plus de "
                            "%d méthodes statiques héritées à relayer, toutes classes "
                            "confondues. Réduisez la profondeur d'héritage ou le nombre de "
                            "méthodes statiques des classes de base." % MAX_INHERITED_METHODS)
            current = superclasses.get(current)
        result[name] = methods
    return result


# Paramètres RELAYÉS en tout par l'API finale d'une soumission (cf. check_relayed_params) : le
# code généré (bouchons du noteur, aiguillage du serveur) écrit au moins une ligne par paramètre.
# 20 000 et non 100 000 : la compilation du NOTEUR expirée ou tuée est « interrompue », sans
# note, et ne doit donc pas être provocable. Mesuré dans les images (1 CPU, 1 Go, la
# configuration de production) : le noteur Rust, qui reçoit TOUTE l'API, de 990 méthodes à 100
# paramètres (99 000) était tué par l'OOM à 1,09 Go ; à 20 000 paramètres il compile en 2,5 s
# et 392 Mo (et le serveur de l'étudiant, compilé AVANT lui, est déjà tué à 1 Go : échec de
# compilation noté). Une solution honnête relaie quelques dizaines de paramètres.
MAX_RELAYED_PARAMS = 20_000

# Fonctions, constructeurs et méthodes RELAYÉS en tout (une entrée = un bouchon dans le noteur et
# une branche dans le serveur). La compilation du NOTEUR expirée ou tuée est « interrompue »,
# sans note (cf. platform_aborted) : elle ne doit pas être provocable par le code soumis. Mesuré
# dans les images (1 CPU, 1 Go, la configuration de production), avant cette borne : le noteur
# Go d'un type nommé par le harnais à 2 731 méthodes à récepteur pointeur et 5 champs (13 600
# copies de champs) prenait 10,6 s et 495 Mo — à 20 000 copies, l'OOM du conteneur devenait
# possible ; noteur Rust de 3 000 types à méthodes par défaut 426 Mo. Les autres restaient loin
# du délai (C++ 1 s, C# 1 s, Java 6,5 s pour 3 700 statiques). Sous les bornes actuelles (1 000
# entrées, 20 000 paramètres, 5 000 copies de champs), pire noteur mesuré : Go jusqu'à ~32 s
# (Go à cache froid, la bibliothèque standard comprise, /box rempli ; ~16 s à vide) et 238 Mo, Rust 2,5 s et 392 Mo, Java
# 2,9 s, C# 2,7 s, C++ 0,4 s — loin des 90 s et du Go de mémoire. Une solution honnête en
# déclare quelques dizaines.
MAX_RELAYED_ENTRIES = 1_000


def relayed_params(method_list=(), obj_list=()):
    """Nombre de paramètres que le code généré relaiera pour cette API. FONCTION PURE (testée).

    `method_list` : [(retour, nom, types)] ; `obj_list` : [(type, constructeurs, méthodes)], un
    constructeur étant une liste de types (C++, Java) ou un tuple qui la porte en second (Go,
    Rust : `(nom, types, …)`)."""
    total = sum(len(types) for _r, _n, types in method_list)
    for _typ, ctors, methods in obj_list:
        total += sum(len(c if isinstance(c, list) else c[1]) for c in ctors)
        total += sum(len(m[2]) for m in methods)
    return total


def relayed_entries(method_list=(), obj_list=()):
    """Nombre de fonctions, constructeurs et méthodes relayés. FONCTION PURE (testée)."""
    return len(method_list) + sum(len(ctors) + len(methods) for _t, ctors, methods in obj_list)


def check_relayed_params(method_list=(), obj_list=(), extra=0, extra_entries=0):
    """Refuse (SubmissionRefused) une API dont le code généré relaierait plus de
    MAX_RELAYED_PARAMS paramètres. FONCTION PURE (testée). Appelée par chaque runner sur son API
    FINALE (fonctions, constructeurs et méthodes, après héritage et arités réduites), avant
    toute génération, sans regarder le harnais : canaris et cas réels sont refusés ensemble.

    Les bornes d'héritage comptent des méthodes, pas leurs paramètres : une base dont la méthode
    a 4 000 paramètres, héritée par 2 500 dérivées (90 Ko), faisait un serveur C++ de 768 M
    caractères (3,6 Go) ; une méthode par défaut de trait Rust, ou une méthode Go promue par
    composition, autant. `extra`, `extra_entries` : paramètres et entrées comptés à part par
    l'appelant (C#, statiques Java par classe). Borne aussi le NOMBRE d'entrées
    (MAX_RELAYED_ENTRIES) : c'est lui qui fait la taille du noteur, dont la compilation expirée
    ne doit jamais venir du code soumis."""
    entries = relayed_entries(method_list, obj_list) + extra_entries
    if entries > MAX_RELAYED_ENTRIES:
        raise SubmissionRefused(
            "API trop grande pour la notation : le code soumis demande de relayer %d fonctions, "
            "méthodes et constructeurs (au plus %d), comptés après héritage et valeurs par "
            "défaut. Réduisez leur nombre." % (entries, MAX_RELAYED_ENTRIES))
    total = relayed_params(method_list, obj_list) + extra
    if total > MAX_RELAYED_PARAMS:
        raise SubmissionRefused(
            "API trop grande pour la notation : le code soumis demande de relayer %d paramètres "
            "(au plus %d), fonctions, méthodes et constructeurs comptés après héritage et "
            "valeurs par défaut. Réduisez le nombre de paramètres, de méthodes héritées ou de "
            "classes dérivées." % (total, MAX_RELAYED_PARAMS))


def dedupe_signatures(signatures):
    """Une signature (nom, types) une seule fois, la PREMIERE vue. PURE (testee).

    Java et C# aplatissent dans UNE classe de bouchons les statiques de toutes les classes du
    code soumis : `Solution.calcul(int)` et une classe d'aide `Aide.calcul(int)` donnaient deux
    bouchons identiques, que le compilateur refusait — une reponse juste notee 0, avec un
    message qui accusait le harnais du prof."""
    seen, result = set(), []
    for ret, ident, types in signatures:
        dedup_key = (ident, tuple(types))
        if dedup_key not in seen:
            seen.add(dedup_key)
            result.append((ret, ident, types))
    return result


def java_relay(ret, ident, types, tvars, handle="__h", target=None, static=False,
               default=False, declaration=False, pad="        "):
    """Lignes d'une méthode RELAYÉE d'un bouchon Java. FONCTION PURE (testée).

    Types simples (int, long, double, boolean, String) : codec typé, comme avant. Tout autre type
    (variable de type, Object, type encadré, objet du code soumis) voyage ÉTIQUETÉ
    (`MooditRpc.dyn` à l'aller, `MooditRpc.objet` au retour, puis transtypage). `void` est relayé
    sans valeur. Le nom sur le fil porte les types EFFACÉS : la réflexion du serveur compare
    ceux-là (`ajouter(java.lang.Comparable)` pour `ajouter(T)`, `T extends Comparable<T>`)."""
    mtp, rtype = java_split_ret(ret)
    scope = {} if static else dict(tvars or {})
    scope.update(java_type_vars(mtp))
    params = ", ".join("%s a%d" % (java_source_type(t), i) for i, t in enumerate(types))
    args = ", ".join(("a%d" % i) if t in JSON_TYPES else "MooditRpc.dyn(a%d)" % i
                     for i, t in enumerate(types))
    wire = rpc_name(ident, [java_erasure(t, scope) for t in types])
    if target:
        wire = "%s#%s" % (target, wire)
    kind = "void" if rtype == "void" else ("prim" if rtype in JSON_TYPES else "objet")
    head = "public %s%s%s %s(%s)" % ("static " if static else ("default " if default else ""),
                                     (java_source_type(mtp) + " ") if mtp else "",
                                     java_source_type(rtype), ident, params)
    if declaration:
        return [pad + head + ";"]
    if static:
        fn = {"void": "void_", "objet": "objet_"}.get(kind) or JAVA_RPC_FN[JSON_TYPES[rtype]]
        call = 'MooditRpc.%s("%s", new java.lang.Object[]{%s})' % (fn, wire, args)
    else:
        fn = {"void": "mvoid", "objet": "mobjet"}.get(kind) or "m" + JSON_TYPES[rtype].lower()
        call = 'MooditRpc.%s(%s, "%s", new java.lang.Object[]{%s})' % (fn, handle, wire, args)
    if kind == "void":
        body = call + ";"
    elif kind == "objet":
        body = "return (%s) %s;" % (java_source_type(rtype), call)
    else:
        body = "return %s;" % call
    lines = [pad + '@java.lang.SuppressWarnings("unchecked")'] if kind == "objet" else []
    return lines + [pad + head + " {", pad + "    " + body, pad + "}"]


def java_static_field(ftype, fname, owner, pad="        "):
    """Ligne d'un champ `static final` relayé d'un bouchon Java. FONCTION PURE (testée). Le nom
    sur le fil, `Classe#<champ>NOM`, ne peut pas être celui d'une méthode."""
    wire = "%s#<champ>%s" % (owner, fname)
    if ftype in JSON_TYPES:
        call = 'MooditRpc.%s("%s", new java.lang.Object[]{})' % (JAVA_RPC_FN[JSON_TYPES[ftype]], wire)
        return [pad + "public static final %s %s = %s;" % (java_source_type(ftype), fname, call)]
    return [pad + '@java.lang.SuppressWarnings("unchecked")',
            pad + 'public static final %s %s = (%s) MooditRpc.objet_("%s", new java.lang.Object[]{});'
            % (java_source_type(ftype), fname, java_source_type(ftype), wire)]


def java_type_param_names(tvars):
    """`<T, U>` (noms seuls) d'un dict de variables de type, ou "". PURE."""
    return "<%s>" % ", ".join(tvars) if tvars else ""


def java_shape_lines(shape, top=False, main=False, flat=(), self_statics=frozenset()):
    """(lignes d'ouverture et corps, ligne fermante) du bouchon d'une classe ou interface.
    FONCTION PURE (testée). Indentation relative : en-tête à 4 espaces (0 au premier niveau),
    membres à 8 — 4 pour la classe principale."""
    name, kind = shape["name"], shape["kind"]
    simple = name.split(".")[-1]
    tvars, tparams = shape.get("tvars") or {}, shape.get("tparams") or ""
    head_pad = "" if (top or main) else "    "
    pad = "    " if main else "        "
    seal = "sealed " if shape.get("sealed") else ("non-sealed " if shape.get("non_sealed") else "")
    if kind == "interface":
        head = "%s%sinterface %s%s" % ("public " if (main or not top) else "", seal, simple, tparams)
        if shape.get("implements"):
            head += " extends " + ", ".join(shape["implements"])
    elif kind == "shell":
        head = "%s%sfinal class %s" % ("public " if (main or not top) else "",
                                       "static " if not (top or main) else "", simple)
    else:
        prefix = "public " if (main or not top) else ""
        if not (top or main):
            prefix += "static "
        if shape.get("abstract"):
            prefix += "abstract "
        elif shape.get("final", True) and not seal:
            prefix += "final "
        head = "%s%sclass %s%s extends %s" % (prefix, seal, simple, tparams,
                                              shape.get("extends") or "MooditObjet")
        if shape.get("implements"):
            head += " implements " + ", ".join(shape["implements"])
    if shape.get("sealed"):
        head += " permits " + ", ".join(shape["permits"])
    lines = [head_pad + head + " {"]
    # Champs `static final` (constantes d'énumération comprises) : lus au serveur à
    # l'initialisation du bouchon — `Couleur.ROUGE == Couleur.VERT` compare les poignées.
    for ftype, fname in shape.get("sfields") or ():
        lines += java_static_field(ftype, fname, name, pad)
    if kind == "shell":
        lines.append(pad + "private %s() {}" % simple)
    elif kind == "class":
        if not shape.get("abstract"):
            for types in shape.get("ctors") or ():
                params = ", ".join("%s a%d" % (java_source_type(t), i) for i, t in enumerate(types))
                args = ", ".join(("a%d" % i) if t in JSON_TYPES else "MooditRpc.dyn(a%d)" % i
                                 for i, t in enumerate(types))
                wire = rpc_name(name, [java_erasure(t, tvars) for t in types])
                lines += [pad + "public %s(%s) {" % (simple, params),
                          pad + "    super(new MooditRpc.Poignee(MooditRpc.nouvelle(\"%s\", "
                                "new java.lang.Object[]{%s})));" % (wire, args),
                          pad + "}"]
        lines.append(pad + "protected %s(MooditRpc.Poignee p) { super(p); }" % simple)
    defaults = shape.get("defaults") or set()
    for ret, ident, types in shape.get("methods") or ():
        if kind == "interface":
            if (ident, tuple(types)) in defaults:
                lines += java_relay(ret, ident, types, tvars, handle="MooditRpc.poignee(this)",
                                    default=True, pad=pad)
            else:
                lines += java_relay(ret, ident, types, tvars, declaration=True, pad=pad)
        else:
            lines += java_relay(ret, ident, types, tvars, pad=pad)
    for ret, ident, types in shape.get("statics") or ():
        # La CLASSE voyage avec le nom (`Aide#calcul(int)`) : sans elle, le serveur cherchait
        # d'abord dans la classe principale, et une statique homonyme `Solution.calcul` y était
        # exécutée à la place d'`Aide.calcul` — faux verdict, sans diagnostic.
        lines += java_relay(ret, ident, types, {}, target=name, static=True, pad=pad)
    own = {(m[1], tuple(m[2])) for m in shape.get("methods") or ()}
    for ret, ident, types in flat:
        # Statique d'une AUTRE classe aplatie ici : jamais sur la signature d'une méthode
        # d'instance du bouchon (« already defined »). Statique de la principale, PROPRE OU
        # HÉRITÉE (`self_statics`) : la classe voyage avec le nom, comme pour une secondaire.
        if (ident, tuple(types)) in own:
            continue
        target = name if (ident, tuple(types)) in self_statics else None
        lines += java_relay(ret, ident, types, {}, target=target, static=True, pad=pad)
    # Type SCELLÉ : aucune classe anonyme ni lambda ne peut l'implémenter, et un MooditImpl non
    # permis ne compilerait pas (ou rendrait le `switch` du harnais non exhaustif).
    if shape.get("impl") is not None and (kind == "interface" or shape.get("abstract")) \
            and not shape.get("sealed"):
        # Objet d'une classe ABSTRAITE ou d'une INTERFACE rendu par le code soumis (classe
        # anonyme, lambda, sous-classe sans bouchon) : la fabrique le reçoit sous ce bouchon
        # concret, qui relaie toutes les méthodes visibles.
        names = java_type_param_names(tvars)
        parent = ("extends MooditObjet implements %s%s" if kind == "interface"
                  else "extends %s%s") % (simple, names)
        lines.append(pad + "%sfinal class MooditImpl%s %s {"
                     % ("" if kind == "interface" else "public static ", tparams, parent))
        lines.append(pad + "    MooditImpl(MooditRpc.Poignee p) { super(p); }")
        for ret, ident, types in shape["impl"]:
            lines += java_relay(ret, ident, types, tvars, pad=pad + "    ")
        lines.append(pad + "}")
    return lines, head_pad + "}"


def java_factory_source(shapes):
    """Fabrique du noteur : nom BINAIRE envoyé par le serveur → bouchon de la poignée (classe
    concrète, ou MooditImpl d'une classe abstraite ou d'une interface). PURE (testée)."""
    lines = ["final class MooditFabrique {",
             "    private MooditFabrique() {}",
             "    @java.lang.SuppressWarnings({\"rawtypes\", \"unchecked\"})",
             "    static MooditObjet cree(java.lang.String c, int h) {",
             "        MooditRpc.Poignee p = new MooditRpc.Poignee(h);",
             "        switch (c) {"]
    for shape in shapes:
        if shape["kind"] == "shell" or (shape.get("sealed") and (
                shape["kind"] == "interface" or shape.get("abstract"))):
            continue
        concrete = shape["name"] + (".MooditImpl" if shape["kind"] == "interface"
                                    or shape.get("abstract") else "")
        lines.append('            case "%s": return new %s(p);'
                     % (shape["name"].replace(".", "$"), concrete))
    lines += ["            default: throw new java.lang.IllegalStateException(\"classe sans bouchon : \" + c);",
              "        }", "    }", "}"]
    return "\n".join(lines)


def java_stub_file(class_name, method_list, shapes, self_statics=frozenset()):
    """Fichier-BOUCHON compilé avec le harnais : mêmes classes, mêmes signatures, corps = appel
    RPC. FONCTION PURE (testée). Aucune ligne de code étudiant n'entre dans ce programme.

    `shapes` : une forme par classe ou interface bouchonnée (cf. java_api_model) ; la classe
    principale (`class_name`) reçoit en plus les statiques APLATIES de toutes les classes
    (`method_list`). Une classe IMBRIQUÉE est rendue dans la coquille de sa classe englobante,
    comme l'étudiant l'a écrite (`Solution.Carre`, `Tree.Node`) ; une englobante sans bouchon
    devient une coquille vide. Une classe de PREMIER NIVEAU (`class Rectangle` à côté de
    Solution) reste hors de la principale : rangée dedans, `new Rectangle(3, 4)` ne compilait
    plus."""
    by_name = collections.OrderedDict((s["name"], s) for s in shapes)
    main = by_name.get(class_name) or {"name": class_name, "kind": "shell"}
    children, roots = collections.OrderedDict(), []
    for name in by_name:
        if name == class_name:
            continue
        current = name
        while "." in current:
            parent = current.rsplit(".", 1)[0]
            siblings = children.setdefault(parent, [])
            if current in siblings:
                break
            siblings.append(current)
            current = parent
        else:
            if current != class_name and current not in roots:
                roots.append(current)

    def render(name, level):
        shape = by_name.get(name) or {"name": name, "kind": "shell"}
        body, close = java_shape_lines(shape, top=(level == 0))
        pad = "    " * max(level - 1, 0)
        out = [pad + line for line in body]
        for child in children.get(name, ()):
            out += render(child, level + 1)
        out.append(pad + close)
        return out

    # Les statiques de la principale sont dans la liste aplatie (adressées à elle, self_statics).
    body, close = java_shape_lines(dict(main, statics=()), main=True, flat=method_list,
                                   self_statics=self_statics)
    src_lines = list(body)
    for child in children.get(class_name, ()):
        src_lines += render(child, 1)
    src_lines.append(close)
    for root in roots:
        src_lines += render(root, 0)
    src_lines.append(java_factory_source(list(by_name.values())))
    return "\n".join(src_lines) + "\n"


# Types PUBLICS de premier niveau de java.lang, relevés dans le JDK 25.0.5 de l'image
# moodit-runner-java (système de fichiers jrt:/, classes publiques sans `$`), HORS APERÇU :
# `StableValue` (aperçu en 25) n'est pas utilisable sans --enable-preview, donc par aucun
# harnais. `Compiler` (retiré en 21) et `StringTemplate` (retiré en 23) n'y sont plus : une
# classe soumise de ce nom était refusée à tort. Le bouchon recopie les classes de
# premier niveau du code soumis dans le paquet du NOTEUR ; un type du meme paquet l'emporte sur
# l'import implicite de java.lang. Une `class StringBuffer` soumise detournait donc vers le code
# note le `new StringBuffer(...)` dont le harnais se sert pour calculer l'attendu.
JAVA_LANG_TYPES = frozenset("""
    Appendable AutoCloseable CharSequence Cloneable Comparable Iterable Readable Runnable
    Boolean Byte Character Class ClassLoader ClassValue Double Enum Float IO
    InheritableThreadLocal Integer Long Math Module ModuleLayer Number Object Package Process
    ProcessBuilder ProcessHandle Record Runtime RuntimePermission ScopedValue SecurityManager
    Short StackTraceElement StackWalker StrictMath String StringBuffer StringBuilder
    System Thread ThreadGroup ThreadLocal Throwable Void
    ArithmeticException ArrayIndexOutOfBoundsException ArrayStoreException ClassCastException
    ClassNotFoundException CloneNotSupportedException EnumConstantNotPresentException Exception
    IllegalAccessException IllegalArgumentException IllegalCallerException
    IllegalMonitorStateException IllegalStateException IllegalThreadStateException
    IndexOutOfBoundsException InstantiationException InterruptedException
    LayerInstantiationException MatchException NegativeArraySizeException NoSuchFieldException
    NoSuchMethodException NullPointerException NumberFormatException
    ReflectiveOperationException RuntimeException SecurityException
    StringIndexOutOfBoundsException TypeNotPresentException UnsupportedOperationException
    WrongThreadException
    AbstractMethodError AssertionError BootstrapMethodError ClassCircularityError
    ClassFormatError Error ExceptionInInitializerError IllegalAccessError
    IncompatibleClassChangeError InstantiationError InternalError LinkageError
    NoClassDefFoundError NoSuchFieldError NoSuchMethodError OutOfMemoryError
    StackOverflowError ThreadDeath UnknownError UnsatisfiedLinkError
    UnsupportedClassVersionError VerifyError VirtualMachineError
    Deprecated FunctionalInterface Override SafeVarargs SuppressWarnings
""".split())


def java_shadowed_names(class_names, harness_code):
    """Classes de premier niveau soumises qui masqueraient, dans le noteur, un type de
    java.lang que le HARNAIS emploie. PURE (testée).

    Seul l'emploi par le harnais rend le nom ambigu : une `class Process` que le harnais ne
    nomme pas ne detourne rien, et la refuser mettrait 0 a une reponse juste."""
    bare = blank_code(harness_code or "")
    return [n for n in dict.fromkeys(class_names)
            if n in JAVA_LANG_TYPES and re.search(r"\b%s\b" % re.escape(n), bare)]


def java_grader_source(harness_code, nonce):
    """Programme NOTEUR : runtime RPC + harnais booléen du prof + nonce.

    FONCTION PURE (testée). stdin/stdout sont le tube vers le processus étudiant ; le nonce part
    sur stderr, que l'étudiant ne tient pas. Une exception du harnais vaut faux (fail-closed)."""
    # AUCUN import : les bouchons des classes soumises sont compilés avec le noteur, dans le même
    # paquet, et un import à nom simple l'emporte sur eux. Une classe soumise `PrintStream` ou
    # `BufferedReader` devenait, dans le harnais, celle de java.io — « le harnais ne compile
    # pas » sur une réponse juste. Les quatre classes sont donc nommées en entier.
    # Les types de java.lang du RUNTIME (MooditRpc, main) sont qualifiés (java_qualify_lang)
    # pour la même raison : le bouchon de la classe principale est TOUJOURS écrit, et une
    # `class Exception {}` soumise en tête, sans classe publique (`klass` = Exception), masquait
    # java.lang.Exception pour `catch (Exception e)` — « Le harnais ne compile pas » sur une
    # réponse juste. Le HARNAIS, inséré après, n'est pas touché : un nom de java.lang qu'il
    # emploie fait refuser la classe homonyme (java_shadowed_names).
    return java_qualify_lang("""
final class MooditRpc {
    private static final java.io.BufferedReader ENTREE = new java.io.BufferedReader(
            new java.io.InputStreamReader(System.in, java.nio.charset.StandardCharsets.UTF_8));
    private static final java.io.PrintStream SORTIE = System.out;
    // Flux d'erreur RÉEL (nonce), saisi avec les autres à l'initialisation.
    static final java.io.PrintStream ERREUR = System.err;

    private MooditRpc() {}

    // Initialisation FORCÉE au début de main, avant le harnais : un `System.setOut(tampon)` du
    // harnais avant son premier appel faisait partir les requêtes dans son tampon (noteur
    // bloqué jusqu'au temps limite), un `setErr` y envoyait le nonce.
    // Puis `System.out` du HARNAIS vers nulle part : c'était le tube vers le processus étudiant —
    // une trace du prof (« ATTENDU 42 ») y était lisible par le code noté.
    static void demarre() {
        System.setOut(new java.io.PrintStream(java.io.OutputStream.nullOutputStream()));
    }

    private static final java.security.SecureRandom ALEA = new java.security.SecureRandom();

    /**
     * Un appel = une ligne JSON vers le processus étudiant, une ligne JSON en retour.
     *
     * Chaque appel porte un IDENTIFIANT IMPRÉVISIBLE que la réponse doit renvoyer. Sans lui, le
     * code noté — dont le stdout EST le canal de réponse — n'avait qu'à imprimer
     * {"ok":true,"value":<attendu>} avant même d'être appelé : le noteur consommait cette ligne
     * comme réponse et le harnais passait au vert sur un code faux. Il doit maintenant répondre
     * à la question posée, et il ne peut pas la devancer.
     */
    /** Envoie la requête et attend LA réponse portant cet identifiant. */
    private static synchronized String attend(String id, String requete) {
        // Saut de ligne AVANT la requête, comme les autres noteurs : un System.out.print du
        // harnais sans fin de ligne qui contenait `"id":"` était lu à la place de la requête.
        SORTIE.print("\\n" + requete + "\\n");
        SORTIE.flush();
        try {
            String ligne;
            String marqueur = "\\"id\\":\\"" + id + "\\"";
            while ((ligne = ENTREE.readLine()) != null) {
                // Le code étudiant partage stdout avec les réponses : seule une réponse portant
                // l'identifiant DE CET APPEL compte. Tout le reste est du bruit (ou une tentative
                // de devancer la question) et est ignoré.
                if (ligne.startsWith("{\\"ok\\":") && ligne.contains(marqueur)) { return ligne; }
            }
        } catch (Exception e) {
            // tombe dans l'échec ci-dessous
        }
        throw new RuntimeException("processus etudiant termine");
    }

    private static String echange(String nom, Object[] args) {
        String id = Long.toHexString(ALEA.nextLong()) + Long.toHexString(ALEA.nextLong());
        StringBuilder b = new StringBuilder("{\\"op\\":\\"call\\",\\"id\\":\\"").append(id)
                .append("\\",\\"name\\":\\"").append(nom)
                .append("\\",\\"args\\":[");
        for (int i = 0; i < args.length; i++) {
            if (i > 0) { b.append(','); }
            b.append(litteral(args[i]));
        }
        return attend(id, b.append("]}").toString());
    }

    private static String litteral(Object o) {
        if (o instanceof Brut) { return ((Brut) o).texte; }
        if (o instanceof String) {
            // Hexadécimal : un ], un " ou une barre oblique inverse dans la valeur cassait
            // l'analyse côté serveur, et une réponse JUSTE était notée fausse.
            return "\\"" + hexe((String) o) + "\\"";
        }
        return String.valueOf(o);
    }

    /**
     * Borne un texte relaye sur grader.err qui peut venir du code soumis (GRADER_RELAY_CAP).
     * Sans borne, un code soumis qui leve avec 33 Mio de texte poussait grader.err au plafond
     * de taille, et le cas accusait le HARNAIS d ecrire trop (note_grader_output_lost).
     * Borne en unites UTF-16, sans separer une paire de substituts : un haut substitut
     * orphelin sortait en « ? » sur grader.err.
     */
    static String borne(String texte) {
        if (texte.length() <= 4096) { return texte; }
        int fin = Character.isHighSurrogate(texte.charAt(4095)) ? 4095 : 4096;
        return texte.substring(0, fin) + "...(message tronque)";
    }

    private static String valeur(String reponse) {
        if (reponse.contains("\\"ok\\":false")) {
            // On relaie le message de l'etudiant : c'est le diagnostic du prof (exception dans
            // la fonction notee, methode absente, type inattendu). Aucun secret n'y transite.
            // BORNE : le texte vient du code soumis (cf. borne).
            throw new RuntimeException("appel refuse par le code soumis : " + borne(reponse));
        }
        int i = reponse.indexOf("\\"value\\":");
        if (i < 0) { throw new RuntimeException("reponse sans valeur"); }
        String v = reponse.substring(i + 8).trim();
        if (v.endsWith("}")) { v = v.substring(0, v.length() - 1).trim(); }
        return v;
    }

    /** Construit un objet CHEZ L'ÉTUDIANT et n'en rapporte qu'une poignée. */
    static int nouvelle(String classe, Object[] args) {
        String id = Long.toHexString(ALEA.nextLong()) + Long.toHexString(ALEA.nextLong());
        StringBuilder b = new StringBuilder("{\\"op\\":\\"new\\",\\"id\\":\\"").append(id)
                .append("\\",\\"class\\":\\"").append(classe).append("\\",\\"args\\":[");
        for (int i = 0; i < args.length; i++) {
            if (i > 0) { b.append(','); }
            b.append(litteral(args[i]));
        }
        return Integer.parseInt(valeur(attend(id, b.append("]}").toString())));
    }

    private static String appelMethode(int handle, String nom, Object[] args) {
        String id = Long.toHexString(ALEA.nextLong()) + Long.toHexString(ALEA.nextLong());
        StringBuilder b = new StringBuilder("{\\"op\\":\\"method\\",\\"id\\":\\"").append(id)
                .append("\\",\\"handle\\":").append(handle)
                .append(",\\"name\\":\\"").append(nom).append("\\",\\"args\\":[");
        for (int i = 0; i < args.length; i++) {
            if (i > 0) { b.append(','); }
            b.append(litteral(args[i]));
        }
        return attend(id, b.append("]}").toString());
    }

    static int minteger(int h, String n, Object[] a) { return Integer.parseInt(valeur(appelMethode(h, n, a))); }
    static long mlong(int h, String n, Object[] a) { return Long.parseLong(valeur(appelMethode(h, n, a))); }
    static double mdouble(int h, String n, Object[] a) { return Double.parseDouble(valeur(appelMethode(h, n, a))); }
    static boolean mboolean(int h, String n, Object[] a) { return Boolean.parseBoolean(valeur(appelMethode(h, n, a))); }
    static String mstring(int h, String n, Object[] a) {
        // Même règle que string() : un JSON null est un null Java, pas le texte « null ».
        String v = valeur(appelMethode(h, n, a));
        if (v.equals("null")) { return null; }
        return dechaine(v);
    }

    /** Poignée d'un objet du code soumis, pour le constructeur protégé des bouchons. */
    static final class Poignee {
        final int h;
        Poignee(int h) { this.h = h; }
    }

    /** Argument déjà écrit pour le fil (valeur étiquetée, cf. dyn). */
    static final class Brut {
        final String texte;
        Brut(String texte) { this.texte = texte; }
    }

    /**
     * Bouchons déjà créés, par poignée : le serveur rend la MÊME poignée pour le même objet, et le
     * noteur le même bouchon — `==` sur deux objets rendus par le code soumis garde son sens.
     */
    private static final java.util.HashMap<Integer, MooditObjet> CONNUS = new java.util.HashMap<>();

    // Le PREMIER bouchon d'une poignée reste le sien : créer un bouchon initialise sa classe,
    // dont un champ `static final` relayé (`Couleur.ROUGE`) peut rendre la MÊME poignée — un
    // second bouchon écrasait alors le premier, et `couleur(0) == Couleur.ROUGE` était faux.
    static void enregistre(int h, MooditObjet o) { CONNUS.putIfAbsent(h, o); }

    /** Poignée de l'objet sur lequel une méthode `default` d'interface est appelée. */
    static int poignee(Object o) {
        if (o instanceof MooditObjet) { return ((MooditObjet) o).__h; }
        throw new IllegalArgumentException("objet du harnais, pas du code soumis : " + o);
    }

    /**
     * Valeur d'un paramètre NON SIMPLE (variable de type, Object, type encadré, objet du code
     * soumis), étiquetée : le serveur choisit le codec d'après l'étiquette, pas d'après le type
     * effacé du paramètre. Ce qui ne peut pas voyager (tableau, collection, lambda du harnais)
     * lève : le harnais échoue, et le chemin direct départage.
     */
    static Brut dyn(Object o) {
        if (o == null) { return new Brut("null"); }
        if (o instanceof MooditObjet) { return new Brut("\\"O" + ((MooditObjet) o).__h + "\\""); }
        if (o instanceof String) { return new Brut("\\"" + hexe((String) o) + "\\""); }
        if (o instanceof Integer) { return new Brut("\\"I" + o + "\\""); }
        if (o instanceof Long) { return new Brut("\\"J" + o + "\\""); }
        if (o instanceof Double) { return new Brut("\\"D" + o + "\\""); }
        if (o instanceof Boolean) { return new Brut(((Boolean) o) ? "\\"Z1\\"" : "\\"Z0\\""); }
        throw new IllegalArgumentException("valeur non transportable vers le code soumis : "
                + o.getClass().getName());
    }

    /** Valeur étiquetée rendue par le serveur : objet (par sa poignée), entier, chaîne… */
    static Object objet(String v) {
        v = v.trim();
        if (v.equals("null")) { return null; }
        if (v.length() >= 2 && v.startsWith("\\"")) { v = v.substring(1, v.length() - 1); }
        if (v.isEmpty()) { throw new RuntimeException("valeur illisible"); }
        String r = v.substring(1);
        switch (v.charAt(0)) {
            case 'H': return dehexe(v);
            case 'I': return Integer.valueOf(r);
            case 'J': return Long.valueOf(r);
            case 'D': return Double.valueOf(r);
            case 'Z': return Boolean.valueOf(r.equals("1"));
            case 'O': {
                int sep = r.indexOf(':');
                int h = Integer.parseInt(sep < 0 ? r : r.substring(0, sep));
                MooditObjet connu = CONNUS.get(h);
                if (connu != null) { return connu; }
                MooditObjet neuf = MooditFabrique.cree(sep < 0 ? "" : r.substring(sep + 1), h);
                MooditObjet premier = CONNUS.get(h);
                return premier != null ? premier : neuf;
            }
            default: throw new RuntimeException("valeur illisible");
        }
    }

    static Object mobjet(int h, String n, Object[] a) { return objet(valeur(appelMethode(h, n, a))); }
    static void mvoid(int h, String n, Object[] a) { valeur(appelMethode(h, n, a)); }
    static Object objet_(String nom, Object[] args) { return objet(valeur(echange(nom, args))); }
    static void void_(String nom, Object[] args) { valeur(echange(nom, args)); }

    static int integer(String nom, Object[] args) { return Integer.parseInt(valeur(echange(nom, args))); }
    static long long_(String nom, Object[] args) { return Long.parseLong(valeur(echange(nom, args))); }
    static double double_(String nom, Object[] args) { return Double.parseDouble(valeur(echange(nom, args))); }
    static boolean boolean_(String nom, Object[] args) { return Boolean.parseBoolean(valeur(echange(nom, args))); }
    static String string(String nom, Object[] args) {
        String v = valeur(echange(nom, args));
        // JSON null (sans guillemets) = la fonction a rendu null. Livre comme le TEXTE
        // « null », `== null` etait note faux et `"null".equals(...)` vrai — un faux verdict
        // SILENCIEUX. Une vraie chaine "null" voyage, elle, entre guillemets (puis en hexa).
        if (v.equals("null")) { return null; }
        return dechaine(v);
    }

    private static String dechaine(String v) {
        if (v.length() >= 2 && v.startsWith("\\"")) { v = v.substring(1, v.length() - 1); }
        return dehexe(v);
    }

    /** Mêmes codecs que le serveur : la chaîne ne voyage qu'en hexadécimal. */
    private static String hexe(String s) {
        // Unités UTF-16 (4 chiffres chacune) et non octets UTF-8 : getBytes(UTF_8) changeait
        // une demi-paire de substitution isolée en « ? », et l'argument arrivait mutilé —
        // réponse juste notée fausse. Les deux programmes sont générés : même codec des deux côtés.
        StringBuilder sb = new StringBuilder("H");
        for (int i = 0; i < s.length(); i++) {
            sb.append(String.format("%04x", (int) s.charAt(i)));
        }
        return sb.toString();
    }

    private static String dehexe(String v) {
        v = v.trim();
        if (!v.startsWith("H")) { return v; }
        char[] out = new char[(v.length() - 1) / 4];
        for (int i = 0; i < out.length; i++) {
            out[i] = (char) Integer.parseInt(v.substring(1 + i * 4, 5 + i * 4), 16);
        }
        return new String(out);
    }

}

/**
 * Racine des bouchons : la poignée, et l'égalité, le hachage et le texte RELAYÉS — l'objet du code
 * soumis décide (equals redéfini, record, mère du JDK à égalité de valeur), comme en direct. Avant,
 * le bouchon héritait de l'égalité d'identité d'Object, et `!a.equals(b)` réussissait pour toute
 * soumission (faux « réussi »). Les poignées étant uniques par objet (cf. MooditRpc.CONNUS),
 * l'identité `==` reste celle des objets du code soumis.
 */
abstract class MooditObjet {
    final int __h;

    protected MooditObjet(MooditRpc.Poignee p) {
        this.__h = p.h;
        MooditRpc.enregistre(p.h, this);
    }

    public boolean equals(Object o) {
        return MooditRpc.mboolean(__h, "equals(java.lang.Object)", new Object[]{MooditRpc.dyn(o)});
    }

    public int hashCode() { return MooditRpc.minteger(__h, "hashCode()", new Object[]{}); }

    public String toString() { return MooditRpc.mstring(__h, "toString()", new Object[]{}); }
}

public final class MooditGrader {
    private static boolean harnais() throws Exception {
__CORPS__
    }

    public static void main(String[] args) {
        MooditRpc.demarre();
        boolean ok;
        try {
            ok = harnais();
        } catch (Throwable t) {
            // fail-closed, mais JAMAIS en silence : un harnais qui lève doit le dire au prof
            // (c'est son code, pas celui de l'étudiant). Aucun secret ne transite par là.
            ok = false;
            // Texte relaye SANS saut de ligne : il contient des octets choisis par
            // l etudiant, et une ligne fabriquee est la matiere premiere d une forge.
            // BORNE (MooditRpc.borne) : une NumberFormatException d un bouchon cite la valeur
            // rendue par le code soumis, en entier.
            MooditRpc.ERREUR.println("[MOODIT] harnais: " + MooditRpc.borne(
                    String.valueOf(t).replace((char) 10, ' ').replace((char) 13, ' ')));
        }
        if (ok) {
            // Nonce sur STDERR : stdout est le tube vers l'étudiant, et l'étudiant ne tient
            // aucun descripteur sur ce flux-ci.
            MooditRpc.ERREUR.println();
            MooditRpc.ERREUR.println("__NONCE__");
            MooditRpc.ERREUR.flush();
        }
        System.exit(ok ? 0 : 1);
    }
}
""").replace("__CORPS__", indent_java(harness_code)).replace("__NONCE__", nonce)


def indent_java(body):
    """Corps du harnais dans la méthode, MOT POUR MOT (cf. harness_verbatim). PURE (testée)."""
    return harness_verbatim(body)


def harness_verbatim(code):
    """Harnais inséré TEL QUEL dans un programme généré. FONCTION PURE (testée).

    Il était indenté ligne à ligne : une chaîne qui s'étend sur plusieurs lignes (brute Go entre
    accents graves, chaîne Rust, `R"(…)"` C++, `@"…"` C#, ligne continuée en C) changeait de
    valeur — `a<saut>b` devenait `a<saut>    b`, les deux chemins s'accordaient sur « faux »,
    et une réponse juste recevait 0 sans relecture (revue #246). Et `splitlines()` coupait
    aussi sur U+2028, U+0085 ou le saut de page, que Java et Go laissent dans une chaîne. Seule
    une fin de fichier est retirée ; l'indentation n'a de sens dans aucun de ces langages."""
    return (code or "").rstrip("\r\n")


# Serveur RPC du code soumis (cf. java_server_source, qui qualifie les types de java.lang).
JAVA_SERVER_TEMPLATE = """import java.lang.reflect.Method;
import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;

public final class MooditServer {
    public static void main(String[] args) throws Exception {
        BufferedReader entree =
                new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
        String ligne;
        while ((ligne = entree.readLine()) != null) {
            String reponse;
            try {
                reponse = traite(ligne);
            } catch (Throwable t) {
                // L'IDENTIFIANT DE L'APPEL doit figurer dans la réponse d'erreur comme dans la
                // réponse normale : le noteur n'accepte qu'une ligne portant celui de SON appel.
                // Sans lui, une exception du code soumis (division par zéro, NPE…) n'était jamais
                // consommée, les deux processus s'attendaient, et le cas consommait tout son temps
                // limite pour rendre « Interrompu » au lieu du vrai motif. Les cinq autres
                // langages tenaient déjà cet invariant.
                // La CAUSE, pas l'enveloppe de la reflexion : `InvocationTargetException` seule
                // ne disait rien au prof, alors que `ArithmeticException: / by zero` designe
                // la faute du code soumis.
                Throwable cause = t;
                if (t instanceof java.lang.reflect.InvocationTargetException && t.getCause() != null) {
                    cause = t.getCause();
                }
                reponse = "{\\"ok\\":false,\\"id\\":\\"" + entre(ligne, "\\"id\\":\\"", "\\"")
                        + "\\",\\"error\\":\\"" + String.valueOf(cause).replace('"', '\\'') + "\\"}";
            }
            // « Contrat du canal de réponse » (docker/runners/README.md) : referme une
            // éventuelle ligne partielle écrite par le code soumis, qui sinon se collait à
            // la réponse et la rendait méconnaissable.
            System.out.print("\\n" + reponse + "\\n");
            System.out.flush();
        }
    }

    /** Objets construits CHEZ L'ÉTUDIANT : le noteur n'en connaît que la poignée. */
    private static final java.util.List<Object> OBJETS = new java.util.ArrayList<>();
    /** Poignée de chaque objet déjà transmis : le même objet garde la même poignée (`==`). */
    private static final java.util.IdentityHashMap<Object, Integer> POIGNEES =
            new java.util.IdentityHashMap<>();
    /** Classes et interfaces qui ont un bouchon dans le noteur (noms binaires). */
    private static final java.util.Set<String> BOUCHONS =
            new java.util.HashSet<>(java.util.Arrays.asList(new String[] {__STUBS__}));

    private static int enregistre(Object objet) {
        Integer connu = POIGNEES.get(objet);
        if (connu != null) { return connu; }
        OBJETS.add(objet);
        POIGNEES.put(objet, OBJETS.size() - 1);
        return OBJETS.size() - 1;
    }

    /**
     * Bouchon le plus proche de la classe RÉELLE d'un objet rendu : sa classe, ses mères, puis
     * leurs interfaces. Une classe anonyme ou une lambda arrive sous le bouchon de ce qu'elle
     * étend ou implémente (MooditImpl côté noteur).
     */
    private static String bouchon(Class<?> classe) {
        java.util.ArrayDeque<Class<?>> file = new java.util.ArrayDeque<>();
        for (Class<?> k = classe; k != null; k = k.getSuperclass()) {
            if (BOUCHONS.contains(k.getName())) { return k.getName(); }
            file.addAll(java.util.Arrays.asList(k.getInterfaces()));
        }
        java.util.Set<Class<?>> vus = new java.util.HashSet<>();
        while (!file.isEmpty()) {
            Class<?> i = file.poll();
            if (!vus.add(i)) { continue; }
            if (BOUCHONS.contains(i.getName())) { return i.getName(); }
            file.addAll(java.util.Arrays.asList(i.getInterfaces()));
        }
        return null;
    }

    private static String traite(String ligne) throws Exception {
        String op = entre(ligne, "\\"op\\":\\"", "\\"");
        if (op.equals("new")) { return construit(ligne); }
        if (op.equals("method")) { return methode(ligne); }
        String id = entre(ligne, "\\"id\\":\\"", "\\"");
        String appel = entre(ligne, "\\"name\\":\\"", "\\"");
        // `Aide#calcul(int)` : statique d'une classe NOMMEE par le bouchon, cherchee la seulement.
        String[] classes = new String[] {__CLASSES__};
        int diese = appel.indexOf('#');
        if (diese >= 0) {
            classes = new String[] {appel.substring(0, diese).replace('.', '$')};
            appel = appel.substring(diese + 1);
        }
        if (appel.startsWith("<champ>")) { return champ(id, classes[0], appel.substring(7)); }
        String nom = base(appel);
        String brut = entre(ligne, "\\"args\\":[", "]");
        Object[] args = decoupe(brut);
        Method cible = null;
        // TOUTES les classes du code soumis, principale d'abord : le bouchon aplatit les
        // statiques de toutes les classes dans la classe principale, la recherche doit couvrir
        // le meme perimetre — sinon une statique d'une classe secondaire etait declaree par le
        // bouchon puis introuvable ici, et une reponse juste etait notee 0.
        for (String __c : classes) {
            // Classe NOMMEE (`D#util`) : elle, puis ses classes meres — une statique heritee de
            // `Base` est declaree par le bouchon de `D` (java_inherited_statics), elle doit etre
            // trouvee ici. Sans classe nommee, chaque classe soumise seule, comme avant.
            // Sans l'INITIALISER (`false`) : la vraie JVM n'initialise que la classe qui declare
            // la statique (JLS 12.4.1), au moment d'invoke — un `static {}` de D tournait pour
            // `D.util()` heritee de Base.
            for (Class<?> __k = Class.forName(__c, false, MooditServer.class.getClassLoader());
                    __k != null && cible == null;
                    __k = diese >= 0 ? __k.getSuperclass() : null) {
                for (Method m : __k.getDeclaredMethods()) {
                    // STATIQUE exigee : une methode d'instance de meme signature dans une autre
                    // classe etait retenue la premiere, et son invocation sans objet levait.
                    if (m.getName().equals(nom) && java.lang.reflect.Modifier.isStatic(m.getModifiers())
                            && signe(m.getParameterTypes(), appel, args.length)) {
                        cible = m;
                        break;
                    }
                }
            }
            if (cible != null) { break; }
        }
        if (cible == null) { throw new NoSuchMethodException(nom); }
        cible.setAccessible(true);
        Object[] convertis = new Object[args.length];
        Class<?>[] types = cible.getParameterTypes();
        for (int i = 0; i < args.length; i++) { convertis[i] = convertit(types[i], (String) args[i]); }
        Object valeur = cible.invoke(null, convertis);
        return "{\\"ok\\":true,\\"id\\":\\"" + id + "\\",\\"value\\":"
                + encode(valeur, cible.getReturnType()) + "}";
    }

    /** Champ STATIQUE (`static final`, constante d'énumération) : la classe nommée, puis ses mères. */
    private static String champ(String id, String classe, String nom) throws Exception {
        for (Class<?> __k = Class.forName(classe, false, MooditServer.class.getClassLoader());
                __k != null; __k = __k.getSuperclass()) {
            java.lang.reflect.Field f;
            try { f = __k.getDeclaredField(nom); } catch (NoSuchFieldException e) { continue; }
            if (!java.lang.reflect.Modifier.isStatic(f.getModifiers())) { continue; }
            f.setAccessible(true);
            return "{\\"ok\\":true,\\"id\\":\\"" + id + "\\",\\"value\\":"
                    + encode(f.get(null), f.getType()) + "}";
        }
        throw new NoSuchFieldException(nom);
    }

    private static String construit(String ligne) throws Exception {
        String id = entre(ligne, "\\"id\\":\\"", "\\"");
        String appel = entre(ligne, "\\"class\\":\\"", "\\"");
        String classe = base(appel).replace('.', '$');
        Object[] args = decoupe(entre(ligne, "\\"args\\":[", "]"));
        Class<?> cible = Class.forName(classe);
        for (java.lang.reflect.Constructor<?> c : cible.getDeclaredConstructors()) {
            if (!signe(c.getParameterTypes(), appel, args.length)) { continue; }
            c.setAccessible(true);
            Class<?>[] types = c.getParameterTypes();
            Object[] convertis = new Object[args.length];
            for (int i = 0; i < args.length; i++) {
                convertis[i] = convertit(types[i], (String) args[i]);
            }
            int h = enregistre(c.newInstance(convertis));
            return "{\\"ok\\":true,\\"id\\":\\"" + id + "\\",\\"value\\":" + h + "}";
        }
        throw new NoSuchMethodException("constructeur " + classe);
    }

    private static String methode(String ligne) throws Exception {
        String id = entre(ligne, "\\"id\\":\\"", "\\"");
        String appel = entre(ligne, "\\"name\\":\\"", "\\"");
        String nom = base(appel);
        int handle = Integer.parseInt(entre(ligne + ",", "\\"handle\\":", ",").trim());
        Object[] args = decoupe(entre(ligne, "\\"args\\":[", "]"));
        if (handle < 0 || handle >= OBJETS.size()) { throw new IllegalArgumentException("poignee"); }
        Object instance = OBJETS.get(handle);
        // Classe de l'objet D'ABORD, puis ses classes meres : une methode heritee (`aire()` de
        // `Forme` sur un `Carre`) est declaree par le bouchon, elle doit etre trouvee ici. Une
        // methode PRIVEE d'une mere n'est pas heritee : elle passe apres la methode `default`
        // d'une interface (`D extends Base implements I`, `I.h()` contre `private h()` de Base),
        // en dernier recours seulement (harnais imbrique qui l'appelle sur une Base).
        for (int passe = 0; passe < 2; passe++) {
        if (passe == 1) {
            for (Method m : instance.getClass().getMethods()) {
                if (!m.isDefault() || !m.getName().equals(nom)
                        || !signe(m.getParameterTypes(), appel, args.length)) {
                    continue;
                }
                Class<?>[] types = m.getParameterTypes();
                Object[] convertis = new Object[args.length];
                for (int i = 0; i < args.length; i++) {
                    convertis[i] = convertit(types[i], (String) args[i]);
                }
                return "{\\"ok\\":true,\\"id\\":\\"" + id + "\\",\\"value\\":"
                        + encode(m.invoke(instance, convertis), m.getReturnType()) + "}";
            }
        }
        for (Class<?> k = instance.getClass(); k != null; k = k.getSuperclass()) {
            for (Method m : k.getDeclaredMethods()) {
                if (!m.getName().equals(nom) || java.lang.reflect.Modifier.isStatic(m.getModifiers())
                        || !signe(m.getParameterTypes(), appel, args.length)) {
                    continue;
                }
                boolean heritee = k == instance.getClass()
                        || !java.lang.reflect.Modifier.isPrivate(m.getModifiers());
                if (heritee == (passe == 1)) {
                    continue;
                }
                // Méthode d'une classe du JDK (equals d'Object, d'ArrayList…) : publique, invoquée
                // telle quelle ; java.base refuse setAccessible sur ses membres non exportés.
                try { m.setAccessible(true); } catch (RuntimeException e) { }
                Class<?>[] types = m.getParameterTypes();
                Object[] convertis = new Object[args.length];
                for (int i = 0; i < args.length; i++) {
                    convertis[i] = convertit(types[i], (String) args[i]);
                }
                return "{\\"ok\\":true,\\"id\\":\\"" + id + "\\",\\"value\\":"
                        + encode(m.invoke(instance, convertis), m.getReturnType()) + "}";
            }
        }
        }
        // Signature SPÉCIALISÉE par le bouchon (`interface IntOp extends Op<Integer>` : relais
        // `ap(java.lang.Integer)`) quand la classe réelle — une lambda, une méthode héritée
        // `ap(T)` — n'a que l'effacement de la déclaration, `ap(java.lang.Object)` : la SEULE
        // méthode publique de même nom et arité qui accepte ces types, comme javac l'aurait liée.
        Method seule = null;
        for (Method m : instance.getClass().getMethods()) {
            if (!m.getName().equals(nom) || java.lang.reflect.Modifier.isStatic(m.getModifiers())
                    || !accepte(m.getParameterTypes(), appel, args.length)) {
                continue;
            }
            if (seule != null) { throw new NoSuchMethodException(nom); }
            seule = m;
        }
        if (seule != null) {
            try { seule.setAccessible(true); } catch (RuntimeException e) { }
            Class<?>[] types = seule.getParameterTypes();
            Object[] convertis = new Object[args.length];
            for (int i = 0; i < args.length; i++) {
                convertis[i] = convertit(types[i], (String) args[i]);
            }
            return "{\\"ok\\":true,\\"id\\":\\"" + id + "\\",\\"value\\":"
                    + encode(seule.invoke(instance, convertis), seule.getReturnType()) + "}";
        }
        throw new NoSuchMethodException(nom);
    }

    /** Chaque type de `appel` (nom binaire effacé) est-il ACCEPTÉ par le paramètre ? */
    private static boolean accepte(Class<?>[] types, String appel, int arite) {
        if (types.length != arite) { return false; }
        int p = appel.indexOf('(');
        if (p < 0) { return false; }
        String liste = appel.substring(p + 1, appel.length() - 1);
        String[] noms = liste.isEmpty() ? new String[0] : liste.split(",");
        if (noms.length != arite) { return false; }
        for (int i = 0; i < arite; i++) {
            if (types[i].isPrimitive()) {
                if (!types[i].getName().equals(noms[i])) { return false; }
                continue;
            }
            try {
                Class<?> k = Class.forName(noms[i], false, MooditServer.class.getClassLoader());
                if (!types[i].isAssignableFrom(k)) { return false; }
            } catch (ClassNotFoundException e) {
                return false;
            }
        }
        return true;
    }

    /** Nom sans sa signature : `f(int,double)` donne `f`. */
    private static String base(String appel) {
        int p = appel.indexOf('(');
        return p < 0 ? appel : appel.substring(0, p);
    }

    /**
     * La surcharge VISEE par le bouchon : memes types de parametres, dans l'ordre. Le nom et
     * l'arite seuls prenaient la premiere de meme arite, et une reponse juste pouvait etre
     * notee fausse des que le code soumis declarait f(int) et f(double).
     */
    private static boolean signe(Class<?>[] types, String appel, int arite) {
        if (types.length != arite) { return false; }
        int p = appel.indexOf('(');
        if (p < 0) { return true; }
        StringBuilder b = new StringBuilder();
        for (int i = 0; i < types.length; i++) {
            if (i > 0) { b.append(','); }
            b.append(types[i].getName());
        }
        return b.toString().equals(appel.substring(p + 1, appel.length() - 1));
    }

    private static Object convertit(Class<?> type, String brut) {
        String v = brut.trim();
        // JSON null (sans guillemets) = argument null. Une vraie chaîne « null » voyage entre
        // guillemets, en hexadécimal : sans ce cas, le null du harnais arrivait comme le TEXTE
        // « null » chez l'étudiant — `s == null` faux sur une réponse juste.
        if (v.equals("null") && !type.isPrimitive()) { return null; }
        if (v.length() >= 2 && v.startsWith("\\"")) {
            // Valeur ÉTIQUETÉE (cf. MooditRpc.dyn du noteur) : chaîne, encadré ou objet.
            String c = v.substring(1, v.length() - 1);
            String r = c.isEmpty() ? "" : c.substring(1);
            switch (c.isEmpty() ? ' ' : c.charAt(0)) {
                case 'H': return dehexe(c);
                case 'I': return Integer.valueOf(r);
                case 'J': return Long.valueOf(r);
                case 'D': return Double.valueOf(r);
                case 'Z': return Boolean.valueOf(r.equals("1"));
                case 'O': {
                    int h = Integer.parseInt(r);
                    if (h < 0 || h >= OBJETS.size()) { throw new IllegalArgumentException("poignee"); }
                    return OBJETS.get(h);
                }
                default: throw new IllegalArgumentException("valeur illisible");
            }
        }
        if (type == int.class || type == Integer.class) { return Integer.valueOf(v); }
        if (type == long.class || type == Long.class) { return Long.valueOf(v); }
        if (type == double.class || type == Double.class) { return Double.valueOf(v); }
        if (type == boolean.class || type == Boolean.class) { return Boolean.valueOf(v); }
        if (v.length() >= 2 && v.startsWith("\\"")) { v = v.substring(1, v.length() - 1); }
        return dehexe(v);
    }

    /** Chaîne → HEXADÉCIMAL sur le fil. Un ] ou un " dans la valeur cassait l'analyse. */
    private static String hexe(String s) {
        // Unités UTF-16 (4 chiffres chacune) et non octets UTF-8 : getBytes(UTF_8) changeait
        // une demi-paire de substitution isolée en « ? », et l'argument arrivait mutilé —
        // réponse juste notée fausse. Les deux programmes sont générés : même codec des deux côtés.
        StringBuilder sb = new StringBuilder("H");
        for (int i = 0; i < s.length(); i++) {
            sb.append(String.format("%04x", (int) s.charAt(i)));
        }
        return sb.toString();
    }

    private static String dehexe(String v) {
        v = v.trim();
        if (!v.startsWith("H")) { return v; }
        char[] out = new char[(v.length() - 1) / 4];
        for (int i = 0; i < out.length; i++) {
            out[i] = (char) Integer.parseInt(v.substring(1 + i * 4, 5 + i * 4), 16);
        }
        return new String(out);
    }

    /**
     * Valeur rendue, selon le type DÉCLARÉ : primitive nue, `void` nul, sinon étiquetée — chaîne,
     * encadré, ou objet du code soumis par sa poignée et le bouchon de sa classe.
     */
    private static String encode(Object valeur, Class<?> type) {
        if (type == void.class) { return "null"; }
        if (type.isPrimitive()) { return String.valueOf(valeur); }
        if (valeur == null) { return "null"; }
        if (valeur instanceof String) { return "\\"" + hexe((String) valeur) + "\\""; }
        if (valeur instanceof Integer) { return "\\"I" + valeur + "\\""; }
        if (valeur instanceof Long) { return "\\"J" + valeur + "\\""; }
        if (valeur instanceof Double) { return "\\"D" + valeur + "\\""; }
        if (valeur instanceof Boolean) { return ((Boolean) valeur) ? "\\"Z1\\"" : "\\"Z0\\""; }
        String classe = bouchon(valeur.getClass());
        if (classe == null) {
            throw new IllegalArgumentException("valeur non transportable vers le harnais : "
                    + valeur.getClass().getName());
        }
        return "\\"O" + enregistre(valeur) + ":" + classe + "\\"";
    }

    private static String entre(String s, String debut, String fin) {
        int i = s.indexOf(debut);
        if (i < 0) { return ""; }
        int j = s.indexOf(fin, i + debut.length());
        return j < 0 ? "" : s.substring(i + debut.length(), j);
    }

    private static Object[] decoupe(String brut) {
        if (brut.trim().isEmpty()) { return new Object[0]; }
        java.util.List<String> parts = new java.util.ArrayList<>();
        boolean chaine = false;
        StringBuilder courant = new StringBuilder();
        for (int i = 0; i < brut.length(); i++) {
            char c = brut.charAt(i);
            if (c == '"') { chaine = !chaine; courant.append(c); }
            else if (c == ',' && !chaine) { parts.add(courant.toString()); courant.setLength(0); }
            else { courant.append(c); }
        }
        parts.add(courant.toString());
        return parts.toArray();
    }
}
"""


def java_qualify_lang(source):
    """Qualifie (`java.lang.String`) chaque type de java.lang nommé simplement. PURE (testée).

    Le serveur généré est compilé DANS le paquet du code soumis : une classe soumise du même
    nom (`class Long`, `class String`) l'emporte sur l'import implicite de java.lang, et le
    serveur ne compilait plus — « Erreur interne du noteur » et 0 sur une réponse juste. Les
    noms déjà qualifiés (précédés d'un point) et les annotations sont laissés tels quels."""
    return JAVA_LANG_WORD.sub(r"java.lang.\1", source)


JAVA_LANG_WORD = re.compile(r"(?<![\w.$@])(%s)(?![\w$])"
                            % "|".join(sorted(JAVA_LANG_TYPES, key=len, reverse=True)))


def java_server_source(class_names, stubbed=()):
    """Programme ÉTUDIANT : son code, plus une boucle qui répond aux appels par RÉFLEXION.

    FONCTION PURE (testée). Aucun nonce, aucun harnais, aucun attendu : ce processus ne peut
    rien apprendre du verdict, et rien de ce qu'il écrit ne peut le produire. Les noms des
    classes soumises sont insérés APRÈS la qualification : ce sont des chaînes, à garder."""
    return java_qualify_lang(JAVA_SERVER_TEMPLATE).replace(
        "__CLASSES__", ", ".join(chr(34) + n + chr(34) for n in class_names)).replace(
        "__STUBS__", ", ".join(chr(34) + n + chr(34) for n in stubbed))


# ─────────────────────────── Go : paquets du harnais ───────────────────────────
# Le harnais Go emploie ces paquets sous leur nom (noteur et programme direct les importent s'il
# les nomme) ; le reste du chemin Go est plus bas (inventaire go/types, miroirs, moodit_rt).
GO_HARNESS_PACKAGES = frozenset(("fmt", "math", "strings"))


def harness_mentions(harness_code, name):
    """Le harnais emploie-t-il ce nom ? FONCTION PURE (testée).

    Recherche du MOT dans le CODE du harnais, commentaires et littéraux blanchis (blank_code,
    chaînes brutes Go comprises) : un `max` cité en commentaire n'emploie rien, et faisait
    refuser la fonction d'aide `max` d'une réponse juste (revue #246).

    Le harnais est blanchi et découpé en mots UNE fois (_harness_words, en cache) : appelée pour
    chaque nom soumis, la fonction le reblanchissait à chaque fois — 3,8 s par cas pour 4 000
    fonctions soumises, hors de tout délai (revue #246)."""
    if re.fullmatch(r"\w+", name):
        return name in _harness_words(harness_code or "")
    code = blank_code(harness_code or "", backticks=True)
    return re.search(r"(?<!\w)%s(?!\w)" % re.escape(name), code) is not None


@functools.lru_cache(maxsize=4)
def _harness_words(harness_code):
    """Mots du CODE du harnais (commentaires et littéraux blanchis), pour harness_mentions."""
    return frozenset(re.findall(r"\w+", blank_code(harness_code, backticks=True)))


# Copies de champs admises dans le code généré (cf. check_field_copies) : une structure réelle
# de dix champs et vingt méthodes en demande 200. 5 000 et non 20 000 : le noteur Go recopie
# les champs dans chaque méthode à récepteur pointeur, et 13 600 copies y coûtaient déjà 495 Mo
# à la compilation (1 CPU, 1 Go) — une compilation tuée serait « interrompue », sans note.
MAX_FIELD_COPIES = 5_000


def check_field_copies(obj_list, field_list):
    """Refuse (SubmissionRefused) une API objet dont le code généré recopierait trop de champs.
    FONCTION PURE (testée). Go et Rust.

    En capture de champs, chaque méthode et chaque constructeur relayés recopient TOUS les
    champs de leur structure (bouchon du noteur, aiguillage du serveur) : F champs et M méthodes
    donnaient F × M lignes générées dans le superviseur, avant toute compilation — une structure
    de 7 000 champs et 1 200 méthodes (100 Ko) dépassait 1,7 Go en Go, 3,7 Go en Rust (502 sans
    verdict). Compté sur toute l'API, sans regarder le harnais : canaris et cas réels sont
    refusés ensemble."""
    total, worst, worst_copies = 0, None, -1
    for typ, ctors, method_list in obj_list:
        if typ not in field_list:
            continue
        copies = len(field_list[typ]) * (len(method_list) + len(ctors) + 1)
        total += copies
        if copies > worst_copies:
            worst, worst_copies = typ, copies
    if total > MAX_FIELD_COPIES:
        raise SubmissionRefused(
            "Structures trop grandes pour la notation : chaque méthode et chaque constructeur "
            "relayés recopient tous les champs de leur structure, soit %d copies (au plus %d), "
            "dont %d pour « %s ». Réduisez le nombre de champs ou de méthodes."
            % (total, MAX_FIELD_COPIES, worst_copies, worst))


def harness_catches(harness, language):
    """Le harnais ATTRAPE-t-il une erreur (`catch` en Java, `recover` en Go) ? PURE (testée).

    Sur le pont, tout échec d'un appel arrive au harnais comme une exception attrapable :
    `StackOverflowError` ou `System.exit` du code soumis, mort de son processus, erreur fatale
    Go. En direct, ces cas ne sont pas attrapés par `catch (RuntimeException e)` ni par
    `recover()`. Un harnais `try { fact(-1); return false; } catch (RuntimeException e) {…}`
    réussissait donc par RPC sur une récursion sans garde, que le direct note fausse : ses
    réussites sont contre-vérifiées (ExitState.verify_pass). Large exprès."""
    word = {"java": r"\bcatch\b", "csharp": r"\bcatch\b", "cpp": r"\bcatch\b",
            "go": r"\brecover\b"}[language]
    # Texte BRUT, sans blanchiment, dans tous les langages : blank_code ne connaît ni les
    # chaînes verbatim C# (`@"C:\"` : la barre finale lue comme un échappement) ni les text
    # blocks Java (`"""` à guillemets impairs) — tout le harnais qui suit était blanchi, son
    # `catch` compris. Un `catch` dans un commentaire ou une chaîne ne fait qu'ajouter une
    # contre-vérification.
    return bool(re.search(word, harness or ""))


# ───────────────────── Go : inventaire go/types, miroirs, transport par réflexion ─────────────────────
#
# L'API du code soumis est lue par go/types (go_api.go, compilé dans l'image) : types nommés,
# génériques compris, champs, méthodes DÉCLARÉES, fonctions, constantes et variables. Le noteur
# déclare les MÊMES types (mêmes noms, mêmes champs, mêmes paramètres de type) : un littéral
# `Rect{L: 2}`, une affectation, une copie, un switch de types, une méthode promue par
# l'embarquement ou une interface satisfaite s'y comportent comme dans le code soumis. Chaque
# méthode déclarée et chaque fonction y est un bouchon qui transporte receveur, arguments et
# variables du paquet vers le serveur (moodit_rt, go_rt.go), puis réécrit en place ce qui revient.
# Le serveur, compilé dans le paquet du code soumis, n'est qu'une TABLE d'entrées par réflexion :
# fonctions, expressions de méthode, instanciations des génériques qu'emploie le harnais (lues
# par go/types dans un premier noteur, `--discover`).

GO_API = "/opt/moodit/go_api"
# Runtime copié dans les deux modules (go_rt.go, à côté du superviseur dans l'image comme dans le dépôt).
GO_RT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "go_rt.go")
GO_NAME = re.compile(r"[^\W\d]\w{0,200}")
GO_IMPORT_PATH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,200}")
GO_QUOTED = re.compile(r'"(?:[^"\\\n\r]|\\.){0,4000}"')
GO_TYPE_ATOM = re.compile(r"[\w\s*.,|~]")
# Noms prédéclarés de TYPE : le code généré (bouchons, signatures écrites par go/types) les
# emploie ; un `type int struct{}` soumis les rendrait ambigus.
GO_PREDECLARED_TYPES = frozenset("""
    any bool byte comparable complex64 complex128 error float32 float64 int int8 int16 int32
    int64 rune string uint uint8 uint16 uint32 uint64 uintptr
""".split())
# Tous les identifiants prédéclarés (bloc univers) : un nom soumis de premier niveau qui en masque
# un, et que le harnais emploie, détournerait le harnais (`func max` qui rend toujours 4) — refusé.
GO_PREDECLARED = GO_PREDECLARED_TYPES | frozenset("""
    true false iota nil append cap clear close complex copy delete imag len make max min new
    panic print println real recover
""".split())
GO_MAX_ENTRIES = 2000


def go_type_ok(text, limit=4000):
    """Type écrit par go/types, sûr à insérer dans un programme généré. FONCTION PURE (testée).

    Défense en profondeur : l'inventaire vient d'un outil sous l'UID étudiant. Une chaîne qui
    pourrait sortir d'une position de type (`int; func init() {…}`) est refusée : ni saut de
    ligne, ni `=`, ni `:`, ni `/`, `;` seulement dans les accolades d'un struct ou d'une
    interface, `{` seulement après `struct` ou `interface`, chaînes (étiquettes) seulement dans
    un struct, parenthèses et crochets équilibrés."""
    if not isinstance(text, str) or not text or len(text) > limit:
        return False
    stack, i = [], 0
    pairs = {")": "(", "]": "[", "}": "{"}
    while i < len(text):
        c = text[i]
        if c == '"':
            m = GO_QUOTED.match(text, i)
            if not m or not stack or stack[-1] != "{":
                return False
            i = m.end()
            continue
        if c in "([{":
            if c == "{" and not re.search(r"(?<!\w)(?:struct|interface)\s*$", text[:i]):
                return False
            stack.append(c)
        elif c in ")]}":
            if not stack or stack.pop() != pairs[c]:
                return False
        elif c == ";":
            if not stack or stack[-1] != "{":
                return False
        elif c == "<":
            if text[i + 1:i + 2] != "-":
                return False
        elif c == "-":
            if text[i - 1:i] != "<":
                return False
        elif c in "\n\r" or not GO_TYPE_ATOM.fullmatch(c):
            return False
        i += 1
    return not stack


GO_CONST_VALUE = re.compile(
    r"-?\d{1,4000}|\(-?\d{1,4000}\.0\)|\(-?\d{1,4000}\.0 / \d{1,4000}\.0\)"
    r"|\('\\x00' \+ -?\d{1,20}\)|\(0 == 0\)|\(0 != 0\)"
    r"|\(\(-?\d{1,4000}\.0 / \d{1,4000}\.0\) \+ \(-?\d{1,4000}\.0 / \d{1,4000}\.0\)\*1i\)"
    r"|\(-?\d{1,4000}\.0 / \d{1,4000}\.0 \+ -?\d{1,4000}\.0 / \d{1,4000}\.0\*1i\)")


def go_const_ok(value):
    """Valeur de constante de l'inventaire : une des formes qu'écrit go_api, ou une chaîne Go."""
    if not isinstance(value, str) or len(value) > 9000:
        return False
    return bool(GO_CONST_VALUE.fullmatch(value) or GO_QUOTED.fullmatch(value))


def go_alias(path):
    """Alias d'import d'un paquet de la bibliothèque, comme go_api.go l'écrit. PURE."""
    return "moodit_p_" + re.sub(r"[/.\-]", "_", path)


class GoModel:
    """Inventaire go_api VALIDÉ. Toute entrée invalide est écartée (jamais insérée telle quelle)."""

    def __init__(self, inv):
        inv = inv if isinstance(inv, dict) else {}

        def listed(key):
            v = inv.get(key)
            return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []

        def strings(v):
            return [x for x in v if isinstance(x, str)] if isinstance(v, list) else []

        def tparams(v):
            out = []
            for p in v if isinstance(v, list) else []:
                if not (isinstance(p, dict) and isinstance(p.get("name"), str)
                        and GO_NAME.fullmatch(p["name"]) and go_type_ok(p.get("constraint"))):
                    return None
                out.append({"name": p["name"], "constraint": p["constraint"]})
            return out

        def func(f, method=False):
            name = f.get("name")
            if not (isinstance(name, str) and GO_NAME.fullmatch(name)):
                return None
            tps = tparams(f.get("tparams"))
            params, results = strings(f.get("params")), strings(f.get("results"))
            if (tps is None or (method and tps) or len(params) != len(f.get("params") or [])
                    or len(results) != len(f.get("results") or [])
                    or not all(go_type_ok(t) for t in params + results)
                    or len(params) > 64 or len(results) > 64):
                return None
            variadic = f.get("variadic") is True
            if variadic and not params:
                return None
            rtp = strings(f.get("recv_tparams"))
            if len(rtp) != len(f.get("recv_tparams") or []) or not all(
                    n == "_" or GO_NAME.fullmatch(n) for n in rtp):
                return None
            return {"name": name, "tparams": tps, "params": params, "results": results,
                    "variadic": variadic, "ptr": f.get("ptr") is True, "recv_tparams": rtp}

        self.errors = strings(inv.get("errors"))
        self.top_names = [n for n in strings(inv.get("top_names")) if GO_NAME.fullmatch(n)]
        self.imports = [p for p in strings(inv.get("imports")) if GO_IMPORT_PATH.fullmatch(p)]
        self.types, self.functions, self.values = [], [], []
        seen = set()
        for t in listed("types")[:GO_MAX_ENTRIES]:
            name = t.get("name")
            if not (isinstance(name, str) and GO_NAME.fullmatch(name)) or name in seen:
                continue
            tps = tparams(t.get("tparams"))
            under = t.get("underlying")
            kind = t.get("kind") if t.get("kind") in ("struct", "interface", "other") else None
            if tps is None or kind is None or not go_type_ok(under):
                continue
            if t.get("alias") is True and tps:
                continue
            methods = []
            for m in t.get("methods") if isinstance(t.get("methods"), list) else []:
                fm = func(m, method=True) if isinstance(m, dict) else None
                if fm is None:
                    methods = None
                    break
                if fm["recv_tparams"] and len(fm["recv_tparams"]) != len(tps):
                    methods = None
                    break
                methods.append(fm)
            if methods is None:
                continue
            seen.add(name)
            self.types.append({"name": name, "tparams": tps, "kind": kind, "underlying": under,
                               "alias": t.get("alias") is True, "methods": methods,
                               "constraint": kind == "interface" and t.get("constraint") is True})
        for f in listed("functions")[:GO_MAX_ENTRIES]:
            fm = func(f)
            if fm is not None and fm["name"] not in seen and fm["name"] not in ("main", "init"):
                seen.add(fm["name"])
                self.functions.append(fm)
        for v in listed("values")[:GO_MAX_ENTRIES]:
            name, typ = v.get("name"), v.get("type")
            const = v.get("const") is True
            if not (isinstance(name, str) and GO_NAME.fullmatch(name)) or name in seen:
                continue
            if const and not (go_const_ok(v.get("value")) and (typ == "" or go_type_ok(typ))):
                continue
            if not const and not go_type_ok(typ):
                continue
            seen.add(name)
            self.values.append({"name": name, "type": typ, "const": const,
                                "value": v.get("value") if const else ""})
        self.generic_types = {t["name"]: t for t in self.types if t["tparams"]}
        self.generic_functions = {f["name"]: f for f in self.functions if f["tparams"]}

    def declared(self):
        """Noms de premier niveau déclarés par le noteur (miroirs, bouchons, constantes, vars)."""
        return ([t["name"] for t in self.types] + [f["name"] for f in self.functions]
                + [v["name"] for v in self.values])

    def has_api(self):
        return bool(self.functions or any(t["methods"] for t in self.types))


def go_tparams_decl(tps):
    return ("[" + ", ".join("%s %s" % (p["name"], p["constraint"]) for p in tps) + "]") if tps else ""


def go_targs(names):
    return ("[" + ", ".join(names) + "]") if names else ""


def go_signature(f, recv=None):
    """(paramètres, résultats nommés, pointeurs des arguments, pointeurs des résultats)."""
    params, args = [], ([] if recv is None else ["&moodit_r"])
    for i, t in enumerate(f["params"]):
        last = f["variadic"] and i == len(f["params"]) - 1
        params.append("moodit_a%d %s%s" % (i, "..." if last else "", t))
        args.append("&moodit_a%d" % i)
    results = ["moodit_s%d %s" % (i, t) for i, t in enumerate(f["results"])]
    return (", ".join(params), ("(" + ", ".join(results) + ")") if results else "",
            ", ".join(args), ", ".join("&moodit_s%d" % i for i in range(len(results))))


def go_key_expr(base, targs):
    """Expression Go de la clé d'une entrée générique : `"Max[" + Nom[T]() + "]"`."""
    if not targs:
        return '"%s"' % base
    return ('"%s[" + ' % base + ' + "," + '.join("moodit_rt.Nom[%s]()" % a for a in targs)
            + ' + "]"')


def go_mirrors(model, discover=False):
    """Déclarations du noteur : types miroirs, constantes, variables, bouchons. PURE (testée)."""
    out = []
    for t in model.types:
        if t["alias"]:
            out.append("type %s = %s" % (t["name"], t["underlying"]))
        else:
            out.append("type %s%s %s" % (t["name"], go_tparams_decl(t["tparams"]), t["underlying"]))
    for v in model.values:
        if v["const"]:
            out.append("const %s%s = %s" % (v["name"], (" " + v["type"]) if v["type"] else "",
                                            v["value"]))
        else:
            out.append("var %s %s" % (v["name"], v["type"]))
    for t in model.types:
        for m in t["methods"]:
            names = [n if n != "_" else "moodit_T%d" % i for i, n in enumerate(m["recv_tparams"])]
            recv = ("*" if m["ptr"] else "") + t["name"] + go_targs(names)
            params, results, args, res = go_signature(m, recv)
            body = ("    return" if discover else
                    "    moodit_rt.Appel(moodit_rt.Nom[%s]()+\".%s\", []interface{}{%s}, "
                    "[]interface{}{%s})\n    return" % (recv, m["name"], args, res))
            out.append("func (moodit_r %s) %s(%s) %s {\n%s\n}" % (recv, m["name"], params, results,
                                                                 body))
    for f in model.functions:
        params, results, args, res = go_signature(f)
        key = go_key_expr(f["name"], [p["name"] for p in f["tparams"]])
        body = ("    return" if discover else
                "    moodit_rt.Appel(%s, []interface{}{%s}, []interface{}{%s})\n    return"
                % (key, args, res))
        out.append("func %s%s(%s) %s {\n%s\n}" % (f["name"], go_tparams_decl(f["tparams"]), params,
                                                  results, body))
    return out


def go_registered_types(model, insts):
    """Types enregistrés au fil des deux côtés (valeurs dynamiques d'interface) : types nommés
    non génériques et instanciations découvertes. Même liste, même ordre, des deux côtés. Une
    interface de CONTRAINTE (`~int | ~float64`) n'a pas de valeur : `Enregistre[Nombre]` ne
    compilerait pas (« cannot use type Nombre outside a type constraint »)."""
    return [t["name"] for t in model.types if not t["tparams"] and not t["constraint"]] + list(insts)


def go_synced_vars(model, harness_code):
    """Variables du paquet synchronisées à chaque appel : celles que le HARNAIS nomme. FONCTION
    PURE (testée). Les autres restent chez le code soumis : les transporter ne servait à rien,
    et une variable d'un type non transportable (`bufio.NewReader(os.Stdin)`, champ `*os.File`
    derrière une interface) faisait échouer CHAQUE appel. Le serveur les PARCOURT quand même
    (moodit_rt.Autres) : un objet du harnais qu'elles gardent renvoie ses changements. Même
    liste, même ordre, des deux côtés."""
    return [v["name"] for v in model.values
            if not v["const"] and harness_mentions(harness_code, v["name"])]


def go_imports_for(text, model):
    """Imports `moodit_p_…` qu'emploie un texte généré (Go refuse un import inutile)."""
    out = []
    for path in model.imports:
        alias = go_alias(path)
        if re.search(r"(?<!\w)%s\." % re.escape(alias), text):
            out.append('    %s "%s"\n' % (alias, path))
    return "".join(out)


def go_grader_text(model, harness_code, nonce, insts=(), discover=False):
    """Programme NOTEUR Go : miroirs + bouchons + harnais + nonce. PURE (testée)."""
    decls = "\n\n".join(go_mirrors(model, discover))
    used = [p for p in ("fmt", "math", "strings") if harness_mentions(harness_code, p)]
    keep = {"fmt": "var _ = fmt.Sprint\n", "math": "var _ = math.Abs\n",
            "strings": "var _ = strings.Contains\n"}
    if discover:
        main = "func main() {\n    _ = moodit_harnais\n}\n"
    else:
        regs = "".join("    moodit_rt.Enregistre[%s]()\n" % t
                       for t in go_registered_types(model, insts))
        varlist = ", ".join("&" + n for n in go_synced_vars(model, harness_code))
        main = ("func main() {\n" + ("    moodit_rt.Vars(%s)\n" % varlist if varlist else "")
                + regs + '    moodit_rt.Note(moodit_harnais, "%s")\n}\n' % nonce)
    body = (decls + "\n\nfunc moodit_harnais() bool {\n" + harness_verbatim(harness_code)
            + "\n}\n\n" + main)
    imports = ("" if discover else '    moodit_rt "moodit_noteur/moodit_rt"\n')
    imports += "".join('    "%s"\n' % p for p in used) + go_imports_for(body, model)
    return ("package main\n\nimport (\n" + imports + ")\n\n" + "".join(keep[p] for p in used)
            + "\n" + body)


def go_server_text(model, insts=(), finsts=(), synced=None):
    """SERVEUR Go, dans le paquet du code soumis : la table de ses entrées. PURE (testée).
    Aucun nonce, aucun harnais : ce programme ne peut rien apprendre du verdict. `synced` : les
    variables que le harnais nomme (go_synced_vars) ; None : toutes."""
    lines = []
    for t in model.types:
        if t["tparams"]:
            continue
        for m in t["methods"]:
            recv = ("*" if m["ptr"] else "") + t["name"]
            expr = "(%s).%s" % (recv, m["name"]) if m["ptr"] else "%s.%s" % (recv, m["name"])
            lines.append('    moodit_rt.Methode[%s]("%s", %s)' % (recv, m["name"], expr))
    for inst in insts:
        base = inst.split("[", 1)[0]
        t = model.generic_types.get(base)
        for m in t["methods"] if t else ():
            recv = ("*" if m["ptr"] else "") + inst
            expr = "(%s).%s" % (recv, m["name"]) if m["ptr"] else "%s.%s" % (recv, m["name"])
            lines.append('    moodit_rt.Methode[%s]("%s", %s)' % (recv, m["name"], expr))
    for f in model.functions:
        if not f["tparams"]:
            lines.append('    moodit_rt.Fonction("%s", %s)' % (f["name"], f["name"]))
    for name, args in finsts:
        lines.append("    moodit_rt.Fonction(%s, %s%s)" % (go_key_expr(name, args), name,
                                                         go_targs(args)))
    regs = ["    moodit_rt.Enregistre[%s]()" % t for t in go_registered_types(model, insts)]
    if synced is None:
        synced = [v["name"] for v in model.values if not v["const"]]
    varlist = ", ".join("&" + n for n in synced)
    # Variables que le harnais NE nomme pas : jamais transportées, mais parcourues par le
    # serveur à chaque appel (moodit_rt.Autres) — un objet du harnais qu'elles gardent
    # (registre, observateur) renvoie ses changements.
    others = ", ".join("&" + v["name"] for v in model.values
                       if not v["const"] and v["name"] != "_" and v["name"] not in synced)
    body = ("func main() {\n" + ("    moodit_rt.Vars(%s)\n" % varlist if varlist else "")
            + ("    moodit_rt.Autres(%s)\n" % others if others else "")
            + "".join(x + "\n" for x in regs + lines) + "    moodit_rt.Sert()\n}\n")
    return ("package main\n\nimport (\n" + '    moodit_rt "moodit_etu/moodit_rt"\n'
            + go_imports_for(body, model) + ")\n\n" + body)


def go_instantiations(model, found):
    """Instanciations découvertes, VALIDÉES : (types, fonctions). FONCTION PURE (testée)."""
    found = found if isinstance(found, dict) else {}
    types = []
    for t in found.get("types") or []:
        if (isinstance(t, str) and go_type_ok(t, 1000) and "[" in t
                and t.split("[", 1)[0] in model.generic_types and t not in types):
            types.append(t)
    funcs = []
    for f in found.get("functions") or []:
        if not isinstance(f, dict):
            continue
        name, args = f.get("name"), f.get("args")
        g = model.generic_functions.get(name) if isinstance(name, str) else None
        if (g and isinstance(args, list) and len(args) == len(g["tparams"])
                and all(isinstance(a, str) and go_type_ok(a, 1000) for a in args)
                and [name, args] not in funcs):
            funcs.append([name, args])
    return types[:GO_MAX_ENTRIES], funcs[:GO_MAX_ENTRIES]


# Déclaration du `main` de premier niveau, repérée sur le texte BLANCHI (blank_code : mêmes
# positions, commentaires et littéraux effacés) : indentée (`  func main() {`) ou commentée
# (`func main() /* entrée */ {`), elle échappait au motif ancré, le `main` restait à côté de
# celui du code généré (« main redeclared ») et une réponse qui compile seule valait 0 ; une
# ligne `func main() {` dans une chaîne brute, elle, n'est plus réécrite.
# Sans ancre : sur le texte blanchi, `func` suivi d'un identifiant n'est qu'une déclaration de
# premier niveau — `func` seul en fin de ligne (`main() {` à la suivante) ou après une autre
# déclaration (`var X = 1; func main() {}`) échappaient au motif ancré.
GO_MAIN_DECL = re.compile(r"(?<![\w.])func\s+(main)\s*\(\s*\)")


def go_student_without_main(source):
    """Code étudiant dont le `main` est renommé : le serveur généré fournit le point d'entrée.

    FONCTION PURE (testée). Même parade que le `#define main` du chemin C : on ne retire rien du
    code de l'étudiant, on le déplace."""
    source = source or ""
    blanked = blank_code(source, backticks=True)
    out, last = [], 0
    for m in GO_MAIN_DECL.finditer(blanked):
        out.append(source[last:m.start(1)] + "__moodit_student_main")
        last = m.end(1)
    return "".join(out) + source[last:]


# ───────────────────── C / C++ : bouchon et aiguillage TYPÉS, protocole texte ─────────────────────
# Pas de bibliothèque JSON dans ces images : le protocole est une ligne « id|nom|arg|arg », la
# réponse « id|ok|valeur ». Chaque paire noteur/étudiant est du même langage, donc chacune peut
# avoir son protocole — seule compte la propriété : le harnais et le nonce ne sont PAS dans le
# binaire de l'étudiant, qui tourne sous un autre UID.

# `%.17g` et non `%g` : ce format est celui des ARGUMENTS comme des RETOURS, relus par atof.
# `%g` s'arrête à 6 chiffres significatifs — 3.14159265 arrivait tronqué chez l'étudiant et
# 1234567.89 revenait en notation exponentielle, donc une réponse JUSTE était notée fausse.
# 17 chiffres suffisent à garantir l'aller-retour exact d'un double IEEE 754.
C_TYPES = {"int": "%d", "long": "%ld", "double": "%.17g"}


# Lecture d'un champ texte, UNE seule fois pour les cinq sites qui en avaient une copie.
C_READ = {"int": "atoi", "long": "atol", "double": "atof"}


# Un littéral de caractère, et RIEN d'autre : 'x', '\n', '\u{1F600}'. Tout le reste —
# durée de vie Rust, étiquette de boucle, séparateur de chiffres C++ — est une apostrophe
# ordinaire, qui n'ouvre aucun littéral : la prendre pour une ouverture faisait ignorer les
# accolades jusqu'à la fin de la ligne et décalait le compteur pour tout le reste du fichier.
CHAR_LITERAL = re.compile(r"'(?:\\(?:u\{[0-9a-fA-F]{1,6}\}|x[0-9a-fA-F]{2}|.)|[^\\'\n])'")


RAW_STRING_RUST = re.compile(r'r(#*)"')
# Chaîne brute C++ : préfixe d'encodage facultatif (`u8`, `u`, `U`, `L`), `R"`, un délimiteur de
# 0 à 16 caractères (ni parenthèse, ni barre oblique inverse, ni blanc, ni guillemet) puis `(`.
# Elle se termine au PREMIER `)délimiteur"`. Cf. cpp_raw_string_end.
RAW_STRING_CPP = re.compile(r'(?:u8|[uUL])?R"([^()\\\s"]{0,16})\(')


def cpp_raw_string_end(src_text, i):
    """Fin (exclue) de la chaîne brute C++ qui commence en `i`, ou None s'il n'y en a pas.
    FONCTION PURE (testée). Elle ne commence pas au milieu d'un identifiant (`xR"(` est un
    identifiant suivi d'une chaîne ordinaire) ; non terminée, elle va jusqu'à la fin du texte.
    Une seule recherche du terminateur : linéaire."""
    if i > 0 and (src_text[i - 1].isalnum() or src_text[i - 1] == "_"):
        return None
    raw = RAW_STRING_CPP.match(src_text, i)
    if not raw:
        return None
    closed = ")" + raw.group(1) + '"'
    finish = src_text.find(closed, raw.end())
    return len(src_text) if finish < 0 else finish + len(closed)


def code_depths(source):
    """Profondeur d'accolades à chaque position, HORS chaînes et commentaires. PURE (testée).

    Sert à distinguer le PREMIER NIVEAU du reste : une `fn` indentée est une fonction associée
    d'un `impl` ou un helper imbriqué, pas une fonction libre. L'aiguillage généré l'appelait au
    niveau module, où le nom n'existe pas, et le programme de l'étudiant ne compilait plus.

    Un comptage naïf se faisait déséquilibrer par une accolade en LITTÉRAL (`c == '{'`, une
    chaîne de mise en forme, du JSON dans un commentaire) : toutes les fonctions suivantes
    passaient alors pour imbriquées et disparaissaient — un code correct rendait « aucune
    fonction exploitable ». Ce balayage est donc l'UNIQUE appariement d'accolades du fichier,
    partagé par les chemins Rust et C/C++, qui en avaient chacun une copie naïve.

    Règles couvertes : `//` jusqu'à la fin de ligne, `/* */` (imbriqués, comme en Rust), chaînes
    `"…"` et littéraux de caractère `'…'` avec échappements, chaînes brutes `r"…"` et `r#"…"#`
    (Rust) ou `R"(…)"` (C++)."""
    src_text = source or ""
    depths = [0] * len(src_text)
    level = 0
    i = 0
    n = len(src_text)
    block = 0            # profondeur des /* */
    while i < n:
        c = src_text[i]
        if block:
            if src_text.startswith("/*", i):
                block += 1
                depths[i] = level
                depths[i + 1] = level
                i += 2
                continue
            if src_text.startswith("*/", i):
                block -= 1
                depths[i] = level
                depths[i + 1] = level
                i += 2
                continue
            depths[i] = level
            i += 1
            continue
        if src_text.startswith("//", i):
            finish = src_text.find("\n", i)
            finish = n if finish < 0 else finish
            for j in range(i, finish):
                depths[j] = level
            i = finish
            continue
        if src_text.startswith("/*", i):
            block = 1
            depths[i] = level
            depths[i + 1] = level
            i += 2
            continue
        # Motif ancré à la POSITION (match(texte, i)) et tenté sur `r`/`R` seulement : la version
        # précédente découpait src_text[i:] à CHAQUE caractère, soit une copie du reste du
        # fichier par position — quadratique, 6 s pour 100 000 caractères de code soumis (12 s
        # sur une entrée hostile), refaites à chaque cas de la question.
        raw = RAW_STRING_RUST.match(src_text, i) if c == "r" else None
        cpp_end = cpp_raw_string_end(src_text, i) if c in "RuUL" else None
        if raw or cpp_end is not None:
            if raw:
                hashes = raw.group(1)
                closed = '"' + hashes
                begin = i + 1 + len(hashes) + 1
                finish = src_text.find(closed, begin)
                finish = n if finish < 0 else finish + len(closed)
            else:
                # `R"(…)"`, `R"délim(…)délim"`, préfixes `u8R`, `uR`, `UR`, `LR` : un
                # délimiteur non vide était ignoré, et la chaîne finissait au premier `)"`.
                finish = cpp_end
            for j in range(i, finish):
                depths[j] = level
            i = finish
            continue
        if c == "'" and not CHAR_LITERAL.match(src_text, i):
            # L'apostrophe n'ouvre PAS toujours un littéral de caractère : durée de vie Rust
            # (`&'static str`), étiquette de boucle (`'ext: loop`), séparateur de chiffres C++
            # (`1'000`). La prendre pour une ouverture faisait ignorer les accolades jusqu'à la
            # fin de la ligne, décalait le compteur pour tout le reste du fichier, et les
            # fonctions suivantes disparaissaient : un code CORRECT rendait « aucune fonction
            # exploitable ». On ne la traite comme un littéral que si elle en a la FORME.
            depths[i] = level
            i += 1
            continue
        if c in "\"'":
            depths[i] = level
            j = i + 1
            while j < n:
                if src_text[j] == "\\":
                    depths[j] = level
                    if j + 1 < n:
                        depths[j + 1] = level
                    j += 2
                    continue
                depths[j] = level
                if src_text[j] == c:
                    j += 1
                    break
                if src_text[j] == "\n":
                    break        # chaîne non fermée : on ne mange pas le reste du fichier
                j += 1
            i = j
            continue
        if c == "}":
            level -= 1
        depths[i] = level
        if c == "{":
            level += 1
        i += 1
    return depths


def block_end(src_text, begin):
    """Fin du bloc ouvert à `debut` (index de son `{`), par appariement LEXICAL. PURE (testée).

    Même balayage que `code_depths` — une accolade en littéral ou en commentaire ne compte pas —
    au lieu des trois copies naïves qu'en avaient les chemins Rust et C++.

    Les profondeurs sont calculées UNE fois par texte (_fermetures) : recalculées à chaque
    classe, 400 classes C++ prenaient 44 s par cas, hors de tout budget. Même résultat : la
    première accolade fermante après `debut` à la même profondeur, trouvée par dichotomie."""
    depths, by_level = _closings(src_text)
    entries = by_level.get(depths[begin], [])
    k = bisect.bisect_right(entries, begin)
    return entries[k] if k < len(entries) else len(src_text)


@functools.lru_cache(maxsize=8)
def _closings(src_text):
    """Profondeurs du texte et, par profondeur, positions de ses `}` de CODE. Mémoïsé."""
    depths = code_depths(src_text)
    by_level = {}
    for i, c in enumerate(src_text):
        if c == "}":
            by_level.setdefault(depths[i], []).append(i)
    return depths, by_level


def c_dispatch_key(ident, types):
    """Cle d'aiguillage C/C++ : NOM ET TYPES, `Rect(int,int)`. PURE (testee).

    Le seul nom ne choisit pas une surcharge : avec `Rect()` declare avant `Rect(int, int)`,
    c'est `Rect()` qui etait construit, et une reponse juste etait notee fausse. L'arite seule
    ne departagerait pas `f(int)` de `f(double)`."""
    return "%s(%s)" % (ident, ",".join(types))


# Mots-clés dont le serveur se sert, débarrassés d'une macro du code soumis du même nom :
# `#define int long long` (idiome de programmation compétitive) débordait sur le serveur,
# « 'long long long' is too long », 0 sur une réponse juste. Les retours sont convertis vers
# le type annoncé (`(int) f(…)`) : la fonction de l'étudiant rend alors un `long long`.
C_SERVER_KEYWORDS = ("static", "extern", "const", "char", "int", "long", "double", "void", "if",
                     "else", "return", "while", "for", "sizeof", "new", "template", "class",
                     "constexpr")
# Mots du serveur C++ (cpp_server_source) en plus : un `#define requires …` ou `#define auto …`
# soumis ne les détourne pas — chacun est #undef après le code soumis.
CPP_SERVER_KEYWORDS = C_SERVER_KEYWORDS + (
    "auto", "break", "catch", "continue", "decltype", "delete", "dynamic_cast", "static_cast",
    "const_cast", "reinterpret_cast", "requires", "struct", "try", "typename", "unsigned", "signed",
    "using", "bool", "true", "false", "nullptr", "operator", "float", "short", "throw", "noexcept",
    "this", "std", "virtual", "explicit", "enum", "namespace", "typedef")

# Lecture d'un argument côté SERVEUR : fonctions du runtime sans en-tête (C_SERVER_RUNTIME).
C_SERVER_READ = {"int": "moodit_lit_int", "long": "moodit_lit_long", "double": "moodit_lit_double"}


C_RUNTIME = r'''
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* Ligne de longueur QUELCONQUE : un tampon fixe coupait une reponse longue (chaine, tableau de
   plus de 8 Ko en hexadecimal) en deux lignes, la seconde perdue — le cas expirait. Le tampon
   double tant que la ligne le remplit (sentinelle en derniere position : sur, meme avec un
   octet nul dans la ligne). */
static char *moodit_ligne;
static long moodit_lcap;

static char *moodit_lit_ligne(void) {
    long n = 0;
    if (!moodit_ligne) {
        moodit_lcap = 8192;
        moodit_ligne = (char *) malloc((size_t) moodit_lcap);
        if (!moodit_ligne) { return NULL; }
    }
    for (;;) {
        moodit_ligne[moodit_lcap - 1] = 1;
        if (!fgets(moodit_ligne + n, (int) (moodit_lcap - n), stdin)) { return n ? moodit_ligne : NULL; }
        if (moodit_ligne[moodit_lcap - 1] != 0 || moodit_ligne[moodit_lcap - 2] == '\n'
                || moodit_lcap >= (1L << 28)) {
            return moodit_ligne;
        }
        n = moodit_lcap - 1;
        char *plus = (char *) realloc(moodit_ligne, (size_t) moodit_lcap * 2);
        if (!plus) { return moodit_ligne; }
        moodit_ligne = plus;
        moodit_lcap *= 2;
    }
}

/* Saut de ligne AVANT la requete : le stdout du noteur est aussi celui du harnais, et un
   `printf("dbg");` sans fin de ligne se collait a la requete suivante — le serveur ne la
   reconnaissait plus, le cas expirait, 0 sur une reponse juste. Une ligne vide est ignoree. */
/* Canal des requetes : une COPIE du descripteur 1, prise avant main ; le descripteur 1 du
   harnais pointe ensuite vers /dev/null. Un `printf("ATTENDU 42")` de debogage du prof partait
   sinon dans le tube du processus etudiant, qui pouvait le lire. Fonctions liees par leur nom
   d'assembleur : aucun en-tete POSIX de plus, aucun nom reserve de plus pour le harnais. */
#ifdef __cplusplus
extern "C" {
#endif
extern int moodit_dup(int) __asm__("dup");
extern int moodit_dup2(int, int) __asm__("dup2");
extern int moodit_open(const char *, int, ...) __asm__("open");
extern int moodit_close(int) __asm__("close");
extern FILE *moodit_fdopen(int, const char *) __asm__("fdopen");
#ifdef __cplusplus
}
#endif
static FILE *moodit_canal;

__attribute__((constructor)) static void moodit_prend_canal(void) {
    int copie = moodit_dup(1);
    moodit_canal = copie >= 0 ? moodit_fdopen(copie, "w") : NULL;
    if (!moodit_canal) { moodit_canal = stdout; return; }
    int nul = moodit_open("/dev/null", 1);
    if (nul >= 0) { moodit_dup2(nul, 1); moodit_close(nul); }
}

static void moodit_envoie(const char *requete) {
    fputc('\n', moodit_canal);
    fputs(requete, moodit_canal);
    fputc('\n', moodit_canal);
    fflush(moodit_canal);
}

/* Lit la reponse PORTANT L'IDENTIFIANT demande ; tout le reste est du bruit (ou une tentative
   de devancer la question, le stdout du code note etant le canal de reponse). */
static const char *moodit_attend(const char *id) {
    while (moodit_lit_ligne()) {
        char *sep = strchr(moodit_ligne, '|');
        if (!sep) { continue; }
        *sep = '\0';
        if (strcmp(moodit_ligne, id) != 0) { continue; }
        return sep + 1;
    }
    return NULL;
}

/* Valeur de la reponse, ou arret net : factorise ce que chaque bouchon faisait a la main. */
static const char *moodit_valeur(const char *id) {
    const char *reponse = moodit_attend(id);
    if (!reponse || strncmp(reponse, "ok|", 3) != 0) {
        fprintf(stderr, "[MOODIT] appel refuse par le code soumis\n");
        exit(3);
    }
    return reponse + 3;
}

'''


C_GRADER_HEADER = "#include <math.h>\n#include <stdbool.h>\n"
# En-têtes du NOTEUR C++ en plus : relais des exceptions (<exception>, <stdexcept>) et runtime
# des bouchons (CPP_GRADER_RUNTIME). La sonde des noms réservés les reprend (c_probe_source).
CPP_GRADER_INCLUDES = ("#include <exception>\n#include <stdexcept>\n#include <string>\n"
                       "#include <unordered_map>\n#include <type_traits>\n")


# En-têtes STANDARD que le code soumis inclut (`#include <utility>`), rendus au harnais dans le
# noteur : au vrai programme, le harnais les voit (`std::as_const`, `std::vector`) ; sans eux,
# « le harnais ne compile pas » — pris à la publication pour un harnais cassé. Fixé par cas
# (run_c_rpc, student_std_includes) ; vide hors d'un cas.
STUDENT_STD_INCLUDES = ""
STUDENT_INCLUDE_LINE = re.compile(r"^[ \t]*#[ \t]*include[ \t]*<([A-Za-z0-9_+]+(?:/[A-Za-z0-9_+]+)*"
                                  r"(?:\.(?:h|hpp|hh))?)>", re.M)
STUDENT_MAX_INCLUDES = 64


def student_std_includes(source, lines=()):
    """Lignes `#include <…>` du code soumis RÉELLEMENT suivies par le préprocesseur (`lines`,
    numéros rendus par clang, cpp_api « include_lines » : un `#include <windows.h>` sous `#ifdef
    _WIN32` ou `#if 0` n'y est pas — recopié, il cassait le noteur et la sonde), hors
    commentaires et chaînes (source blanchie), au plus STUDENT_MAX_INCLUDES, sans doublon :
    noms d'en-têtes sans chemin relatif ni absolu. FONCTION PURE (testée)."""
    text, keep = blank_code(source or ""), set(lines)
    names = list(dict.fromkeys(m.group(1) for m in STUDENT_INCLUDE_LINE.finditer(text)
                               if text.count("\n", 0, m.start()) + 1 in keep))
    return "".join("#include <%s>\n" % n for n in names[:STUDENT_MAX_INCLUDES])


# Macro de SÉLECTION de fonctionnalités que le code soumis définit (`#define _GNU_SOURCE`) :
# reprise EN TÊTE du noteur avec ses en-têtes — sans elle, `asprintf` ou `strchrnul` du harnais
# n'étaient pas déclarées (gcc -std=gnu17 ne définit pas _GNU_SOURCE). _GNU_SOURCE SEULE : elle
# ne fait qu'AJOUTER des déclarations, reprise à tort (sous `#if 0`, après un include) elle ne
# retire rien. `_POSIX_C_SOURCE`, `_XOPEN_SOURCE`, `_ISOC11_SOURCE`… RETIRENT _DEFAULT_SOURCE
# (`M_PI` non déclaré) : jamais reprises.
STUDENT_FEATURE_MACRO = re.compile(
    r"^[ \t]*#[ \t]*define[ \t]+(_GNU_SOURCE)(?:[ \t]+(\d+L?))?[ \t]*$", re.M)
STUDENT_STD_MACROS = ""


def student_feature_macros(source):
    """`#define` de sélection de fonctionnalités du code soumis (source blanchie, liste fermée),
    à reprendre en tête du noteur. FONCTION PURE (testée)."""
    found = dict.fromkeys(STUDENT_FEATURE_MACRO.findall(blank_code(source or "")))
    return "".join("#define %s%s\n" % (n, (" " + v) if v else "") for n, v in found)


def c_grader_header(cpp=False, student=True):
    """En-têtes propres au NOTEUR C/C++, avant C_RUNTIME. FONCTION PURE (testée). SEULE source
    des en-têtes du noteur ET de la sonde des noms réservés : en C++, le noteur inclut aussi
    `<exception>` (relais des exceptions du harnais, CPP_GRADER_GUARD), qui déclare à son tour
    `offsetof`, `ptrdiff_t`, `max_align_t`, `nullptr_t`… — absente de la sonde, une fonction
    soumise de ce nom que le harnais emploie donnait « Le harnais ne compile pas » au lieu du
    refus qui la nomme."""
    # `student=False` : en-têtes PROPRES au noteur seulement (sonde des noms réservés, message) —
    # un nom qu'un en-tête inclus par le code soumis déclare (`int time(int)` surchargé avec
    # <ctime>) a le même ensemble de surcharges au vrai programme : rien à refuser.
    return ((STUDENT_STD_MACROS if student else "") + C_GRADER_HEADER
            + (CPP_GRADER_INCLUDES if cpp else "") + (STUDENT_STD_INCLUDES if student else ""))


def c_harness_headers(cpp=False):
    """Noms des en-têtes que voit le harnais C/C++ (ceux de c_grader_header puis de C_RUNTIME),
    triés, pour le message de refus d'un nom réservé. FONCTION PURE (testée) : dérivés des mêmes
    lignes que le noteur et la sonde, ils ne peuvent plus oublier `<exception>` en C++."""
    lines = (c_grader_header(cpp, student=False) + C_RUNTIME).splitlines()
    return sorted({l.split("<", 1)[1].split(">", 1)[0] for l in lines
                   if l.startswith("#include <")})


def c_probe_source(names, cpp=False, classes=(), student=False):
    """Sonde des noms RESERVES du noteur C/C++. FONCTION PURE (testée).

    Reprend exactement les en-tetes que voit le harnais (c_grader_header, puis ceux de
    C_RUNTIME) et declare chaque nom comme une VARIABLE : la sonde compile si et seulement si
    aucun de ces en-tetes ne declare deja ce nom (fonction, surcharge C++ ou mot-cle), et le
    #ifdef attrape les macros (`isnan`, `true` en C), qu'une variable ne heurterait pas."""
    includes = "".join(l + "\n" for l in C_RUNTIME.splitlines() if l.startswith("#include"))
    # `struct N { … };` en plus de `int N;`, pour un TYPE seulement (`classes` : classe C++ du
    # bouchon, ou type déclaré par le code soumis dans le programme direct, en C aussi) : une
    # fonction est renommée par #define après les en-têtes et ne heurte pas une structure
    # homonyme (`int timespec(int)` est libre). En C++, une variable peut masquer une classe de
    # même portée, donc `int timeval;` passait alors que l'en-tête définit `struct timeval` — le
    # bouchon `class timeval` du noteur ne compilait plus (« Le harnais ne compile pas » au lieu
    # du refus qui nomme la classe). La redéfinition d'une structure existante, elle, échoue.
    checks = "".join("#ifdef %s\n#error moodit_reserve\n#endif\nint %s;\n" % (n, n)
                     + ("struct %s { int moodit_x; };\n" % n if n in classes else "")
                     for n in names)
    # `student` : avec les en-têtes que le code soumis inclut — pour les noms que le harnais
    # N'emploie PAS (sonde `hidden` de run_c_rpc) : leurs bouchons vivent aussi dans le SERVEUR,
    # compilé avec ces en-têtes (`struct clock` contre clock() de <iostream>).
    return c_grader_header(cpp, student=student) + includes + checks


# Identifiants RÉSERVÉS À L'IMPLÉMENTATION, règle de CHAQUE langage : en C (C17 7.1.3), tout
# nom qui COMMENCE par `__` ou par `_` suivi d'une majuscule ; en C++ ([lex.name]), aussi tout
# nom qui CONTIENT `__`. Les macros des en-têtes s'y développent (`HUGE_VAL` ->
# `__builtin_huge_val ()`, `isnan` -> `__builtin_isnan`…) : une fonction soumise de ce nom,
# renommée par #define dans le noteur, détournait ces outils vers le code noté. La sonde ne les
# voit pas, et la signature peut même venir d'un bloc `#if 0` (lecture du texte brut). Seuls les
# noms que le HARNAIS emploie passent par un #define (ou un bouchon de classe) : les autres
# fonctions soumises sont libres de porter ces noms (cf. run_c_rpc).
C_IMPL_RESERVED = re.compile(r"^(?:__|_[A-Z])")
CPP_IMPL_RESERVED = re.compile(r"^_[A-Z]|__")


def c_implementation_reserved(names, cpp=False):
    """Noms réservés à l'implémentation parmi `names`, selon la règle du C ou du C++. FONCTION
    PURE (testée)."""
    pattern = CPP_IMPL_RESERVED if cpp else C_IMPL_RESERVED
    return [n for n in dict.fromkeys(names) if pattern.search(n)]


def c_implementation_refusal(harness_names, cpp=False, classes=()):
    """Message de refus si un nom que le HARNAIS emploie est réservé au compilateur (règle du C
    ou du C++), sinon None. FONCTION PURE (testée). `harness_names` : les fonctions et classes
    soumises que le harnais nomme — les seules qui passent par un #define ou un bouchon de
    classe dans le noteur."""
    implementation = c_implementation_reserved(harness_names, cpp=cpp)
    return implementation_reserved_message(implementation, cpp, classes) if implementation else None


def java_shadowed_message(shadowed):
    """Refus d'une classe soumise qui porte le nom d'un type de java.lang employé par le
    harnais. PURE (testée). Même texte, accordé en nombre, que les autres langages : il restait
    au singulier (« Nom de classe réservé », « renommez-la ») avec plusieurs classes."""
    return reserved_name_message(shadowed, "java.lang", classes=set(shadowed))


def implementation_reserved_message(names, cpp=False, classes=()):
    """Refus d'un nom que le harnais emploie et que la norme réserve au compilateur. PURE
    (testée). Le motif est la RÉSERVATION, pas un outil de la bibliothèque : le message ne cite
    aucun en-tête."""
    rule = ("qui commence par « __ » ou par « _ » suivi d'une majuscule, ou qui contient « __ »"
            if cpp else "qui commence par « __ » ou par « _ » suivi d'une majuscule")
    listed = ", ".join("%s « %s »" % ("la classe" if n in classes else "la fonction", n)
                       for n in names)
    if len(names) == 1:
        return ("Identifiant réservé au compilateur : %s. En %s, un nom %s est réservé à "
                "l'implémentation, et le harnais l'emploie ; renommez-le."
                % (listed, "C++" if cpp else "C", rule))
    return ("Identifiants réservés au compilateur : %s. En %s, un nom %s est réservé à "
            "l'implémentation, et le harnais les emploie ; renommez-les."
            % (listed, "C++" if cpp else "C", rule))


def c_reserved_names(names, compiler, std, case_dir, env, classes=(), deadline=None,
                     student=False):
    """Noms de `names` reserves a l'implementation, ou deja declares par les en-tetes du noteur
    (sonde -fsyntax-only, root). `deadline` : échéance (time.monotonic) PARTAGÉE par les sondes
    d'un même cas (run_c_rpc en fait deux en C++) ; par défaut, C_PROBE_BUDGET_S dès l'appel.

    Une seule compilation dans le cas courant (aucun nom reserve) ; en cas d'echec, une sonde
    par nom pour nommer les fautifs dans le message — C_PROBE_MAX au plus, le reste en UNE
    sonde groupee (cf. c_probe_plan) : le nombre de compilations est borne quel que soit le
    nombre de noms."""
    names = list(dict.fromkeys(names))
    impl = c_implementation_reserved(names, cpp=compiler != "gcc")
    names = [n for n in names if n not in impl]
    if not names:
        return impl
    # Dans le dossier PRIVÉ du noteur, sur son tmpfs, et retirées après usage : la sonde n'existe
    # que si le harnais nomme une fonction soumise — jamais pour un canari —, et posée dans le
    # cwd du code soumis, sa seule présence désignait un cas réel ; posée dans /box, même hors de
    # vue, ses créations décalaient les numéros d'inode des fichiers du code soumis créés ensuite
    # (cf. GRADER_PRIVATE). Le compilateur y tourne aussi : cwd, HOME et TMPDIR du noteur.
    tool_env = grader_build_env(case_dir, env)
    private = grader_private_dir(case_dir)
    probe = os.path.join(private, "sonde.c" if compiler == "gcc" else "sonde.cpp")
    probe_out, probe_err = os.path.join(private, "sonde.out"), os.path.join(private, "sonde.err")
    # Délai TOTAL des sondes du cas (une, ou jusqu'à C_PROBE_MAX + 2) : chacune avait le délai
    # d'une compilation (90 s), que le mur du conteneur ne budgétait pas. Une sonde EXPIRÉE ne
    # dit rien du nom : la compter comme un refus accusait un nom innocent ; le cas est
    # interrompu (ToolAborted), à rejouer.
    if deadline is None:
        deadline = time.monotonic() + C_PROBE_BUDGET_S

    def compiles(subset):
        remaining = deadline - time.monotonic()
        code, expired = None, True
        if remaining > 0:
            write_private(probe, c_probe_source(subset, cpp=compiler != "gcc", classes=classes,
                                                student=student))
            code, expired = run_proc([compiler, std, "-fno-builtin", "-fsyntax-only", probe],
                                     private, tool_env, remaining, probe_out, probe_err,
                                     preexec_compile)
        # Expirée OU TUÉE (OOM du cgroup ou de l'hôte : les outils sont à oom_score_adj 500)
        # — par un signal, ou cc1/cc1plus tué sous le pilote gcc/g++, qui sort alors en 1 comme
        # pour un vrai refus (tool_killed) : une sonde morte ne dit rien du nom, et la lire
        # comme « ne compile pas » refusait un nom innocent. Non provocable par le code soumis,
        # et la signature n'y est pas forgeable : la sonde ne porte que des en-têtes et les
        # identifiants (\w+) que le HARNAIS emploie (0,2 s et 50 Mo mesurés, 1 CPU, 1 Go).
        if expired or tool_killed(code, read_capped(probe_err)):
            # Sonde AVEC les en-têtes soumis (student=True : noms que le harnais n'emploie pas,
            # classes homonymes) : le code soumis choisit ces en-têtes et ces noms, et peut la
            # faire durer (64 en-têtes, aides en conflit : 22 s mesurées). Pas une panne : les
            # noms non tranchés comptent comme occupés — écartés du modèle, ou relecture.
            if student:
                return False
            raise ToolAborted(
                TOOL_ABORTED + " : la vérification des noms réservés (compilateur) a dépassé "
                "%d s ou a été arrêtée (machine de correction chargée). Le code soumis n'est pas "
                "en cause : la correction est à rejouer." % C_PROBE_BUDGET_S)
        # Refus de la sonde par SATURATION du tmpfs du noteur (son fichier, sa sortie et le
        # TMPDIR du compilateur y sont) : il ne dit rien du nom non plus. Cas interrompu
        # (note_grader_build_saturation), et plus aucune sonde : elles échoueraient de même.
        if code != 0 and note_grader_build_saturation(read_capped(probe_err)):
            raise ToolAborted(TOOL_ABORTED + " : la vérification des noms réservés n'a pas pu "
                              "écrire ses fichiers (espace de correction saturé). Le code soumis "
                              "n'est pas en cause : la correction est à rejouer.")
        return code == 0

    try:
        if compiles(names):
            return impl
        return impl + [n for group in c_probe_plan(names) if not compiles(group) for n in group]
    finally:
        for leftover in (probe, probe_out, probe_err):
            try:
                os.unlink(leftover)
            except OSError:
                pass


# Sondes INDIVIDUELLES au plus, apres l'echec de la sonde groupee.
C_PROBE_MAX = 8


def c_probe_plan(names):
    """Groupes a sonder apres l'echec de la sonde groupee. FONCTION PURE (testee).

    Les C_PROBE_MAX premiers noms un par un, puis tous les autres en UN groupe : au plus
    C_PROBE_MAX + 1 compilations. Un groupe refuse est rapporte en entier — au-dela de la
    borne, le message nomme donc les candidats, plus forcement le seul fautif."""
    names = list(names)
    groups = [[n] for n in names[:C_PROBE_MAX]]
    if len(names) > C_PROBE_MAX:
        groups.append(names[C_PROBE_MAX:])
    return groups


def reserved_name_message(names, origin, classes=(), neutral=False, recipient="harnais"):
    """Message de refus d'une soumission qui reutilise un nom fourni au harnais. PURE (testée).

    `classes` : ceux des noms qui sont des CLASSES soumises (C++), pour ne pas les appeler
    « fonction ». `neutral` : les noms ne sont pas forcément des fonctions (types, variables,
    constantes Go ; données de la libc comme `stdout` lues par nm) — on dit « nom ».
    `recipient` : qui en souffre — le « harnais », ou le « programme de correction » quand
    c'est le serveur généré qui ne compilerait pas ou se lierait mal."""
    names = list(names)
    listed = ", ".join("« %s »" % n for n in names)
    if neutral:
        if len(names) == 1:
            return ("Nom réservé : %s est déjà fourni au %s par %s. Le %s ne pourrait pas le "
                    "distinguer du vôtre ; renommez-le."
                    % (listed, recipient, origin, recipient))
        return ("Noms réservés : %s sont déjà fournis au %s par %s. Le %s ne pourrait pas les "
                "distinguer des vôtres ; renommez-les." % (listed, recipient, origin, recipient))
    kinds = {"classe" if n in classes else "fonction" for n in names}
    kind = kinds.pop() if len(kinds) == 1 else None
    if len(names) == 1:
        return ("Nom de %s réservé : %s est déjà fourni au harnais par %s. Le harnais ne "
                "pourrait pas distinguer votre %s de celle-ci ; renommez-la."
                % (kind, listed, origin, kind))
    title = "Noms de %ss réservés" % kind if kind else "Noms réservés"
    ours = "vos %ss" % kind if kind else "vos fonctions et classes"
    return ("%s : %s sont déjà fournis au harnais par %s. Le harnais ne pourrait pas distinguer "
            "%s de celles-ci ; renommez-les." % (title, listed, origin, ours))


def c_linked_symbols_message(linked):
    """Refus d'un code qui redéfinit un symbole de la libc lu par nm. PURE (testée). Fonctions
    OU données (`stdout`, `stdin`) : nom neutre ; c'est le programme de correction (le serveur
    lié au code soumis) qui se lierait mal, pas le harnais."""
    return reserved_name_message(linked, "la bibliothèque standard", neutral=True,
                                 recipient="programme de correction")


def go_predeclared_message(reserved):
    """Refus d'un identifiant prédéclaré redéclaré au niveau du paquet (go_refusal) : nom de
    type (le code généré écrit ses signatures avec eux) ou autre identifiant que le harnais
    emploie. PURE (testée). Nom neutre, programme de correction."""
    return reserved_name_message(reserved, "le langage Go (identifiant prédéclaré)",
                                 neutral=True, recipient="programme de correction")


def go_package_message(packages):
    """Refus d'un nom soumis égal à un paquet que le harnais importe. PURE (testée). Fonction
    ou type : nom neutre ; c'est le harnais qui ne verrait plus le paquet."""
    return reserved_name_message(packages, "un paquet Go importé pour le harnais", neutral=True)


# Noteur C++ : une exception du HARNAIS (le code du prof) le terminait par std::terminate,
# sans message — rpc_verdict présentait alors le stderr de l'étudiant comme la cause. Elle est
# attrapée et relayée `[MOODIT] harnais: <what()>`, comme en Java, Go et C#, SANS saut de ligne
# (\n et \r deviennent des espaces : le texte peut venir du code soumis, et une ligne fabriquée
# est la matière première d'une forge ; une ligne qui commence par ce préfixe n'est jamais le
# nonce, que rpc_verdict exige en ligne ENTIÈRE). Défini AVANT les bouchons et leurs #define :
# une fonction soumise nommée `what` ne le renomme pas.
CPP_GRADER_GUARD = r'''
static void moodit_relaie(const char *moodit_texte) {
    fputs("[MOODIT] harnais: ", stderr);
    const char *moodit_t = moodit_texte ? moodit_texte : "";
    // BORNE (GRADER_RELAY_CAP) en octets, coupee sur un DEBUT de caractere UTF-8 : jamais
    // avant un octet de continuation (10xxxxxx), qu un caractere coupe laisserait orphelin.
    unsigned long moodit_fin = 0;
    while (moodit_fin <= 4096 && moodit_t[moodit_fin]) {
        moodit_fin++;
    }
    const bool moodit_coupe = moodit_fin > 4096;
    if (moodit_coupe) {
        moodit_fin = 4096;
        while (moodit_fin > 0 && (((unsigned char) moodit_t[moodit_fin]) & 0xC0) == 0x80) {
            moodit_fin--;
        }
    }
    for (unsigned long moodit_i = 0; moodit_i < moodit_fin; moodit_i++) {
        const char moodit_c = moodit_t[moodit_i];
        fputc((moodit_c == 10 || moodit_c == 13) ? ' ' : moodit_c, stderr);
    }
    if (moodit_coupe) {
        fputs("...(message tronque)", stderr);
    }
    fputc(10, stderr);
}

static int moodit_protege(int (*moodit_h)(void)) {
    try {
        return moodit_h();
    } catch (const std::exception &moodit_e) {
        moodit_relaie(moodit_e.what());
    } catch (...) {
        moodit_relaie("exception (type inconnu)");
    }
    return 0;
}
'''


def c_grader_source(methods, harness_code, nonce):
    """Programme NOTEUR C : bouchons typés + harnais booléen + nonce. PURE (testée). (C++ :
    cpp_grader_source.)"""
    stubs = []
    for ret, ident, types in methods:
        params = ", ".join("%s a%d" % (t, i) for i, t in enumerate(types))
        fmt = "".join("|" + C_TYPES[t] for t in types)
        args = "".join(", a%d" % i for i in range(len(types)))
        reader = C_READ[ret]
        # Prefixe moodit_f_ : le bouchon ne heurte aucune declaration des en-tetes (les noms
        # qu'ils declarent sont de toute facon refuses en amont, voir c_reserved_names).
        stubs.append("""%s moodit_f_%s(%s) {
    char id[40], requete[4096];
    moodit_identifiant(id);
    snprintf(requete, sizeof requete, "%%s|call|%s%s", id%s);
    moodit_envoie(requete);
    return %s(moodit_valeur(id));
}""" % (ret, ident, params or "void", c_dispatch_key(ident, types), fmt, args, reader))
    # Le harnais du prof ne peut pas ajouter d'#include : <math.h> (fabs, sqrt) et <stdbool.h>
    # (true/false en C) lui sont fournis. Les bouchons sont PREFIXES puis renommes par #define.
    # Aucun nom deja declare par ces en-tetes n'arrive jusqu'ici : run_c_rpc refuse avant
    # (c_reserved_names). Sinon le #define detournait vers le code note les `fabs`, `sqrt`,
    # `isnan`… que le harnais utilise comme OUTILS, et une `fabs` soumise qui renvoie 0
    # faisait passer `fabs(f(x) - attendu) < 1e-9` quel que soit f.
    header = c_grader_header(False)
    renames = "".join("#define %s moodit_f_%s\n" % (n, n)
                         for n in dict.fromkeys(ident for _, ident, _ in methods))
    return header + C_RUNTIME + r'''
/* Identifiant IMPREVISIBLE par appel, tire de /dev/urandom : sans lui, le code note pouvait
   imprimer la reponse attendue AVANT la question et faire passer un code faux. */
static void moodit_identifiant(char *sortie) {
    unsigned char brut[8];
    FILE *alea = fopen("/dev/urandom", "rb");
    if (!alea || fread(brut, 1, sizeof brut, alea) != sizeof brut) {
        fprintf(stderr, "[MOODIT] alea indisponible\n");
        exit(4);
    }
    fclose(alea);
    for (int i = 0; i < 8; i++) { sprintf(sortie + i * 2, "%02x", brut[i]); }
    sortie[16] = '\0';
}

''' + "\n\n".join(stubs) + "\n\n" + renames + r'''

static int moodit_harnais(void) {
''' + harness_verbatim(harness_code) + r'''
}

int main(void) {
    if (moodit_harnais()) {
        fputc(10, stderr);
        fputs("''' + nonce + r'''", stderr);
        fputc(10, stderr);
        fflush(stderr);
        return 0;
    }
    return 1;
}
'''


# Runtime du SERVEUR C/C++ : AUCUN en-tête. Le serveur est compilé dans l'unité du code soumis,
# APRÈS lui : tout `#include` y déclarait des centaines de noms que l'étudiant a le droit de
# porter quand il n'inclut pas l'en-tête lui-même — une fonction d'aide `index`, `remove`,
# `div`, `rand`, `select`, `exit`…, un `typedef … uint`, une macro `#define abs(x) …` (essais
# dans l'image : environ 300 noms de stdio/stdlib/string faisaient échouer la compilation d'une
# réponse juste). Les rares fonctions de la libc dont le serveur a besoin sont donc déclarées
# sous un nom `moodit_`, liées au symbole réel par une étiquette d'assembleur (extension gcc et
# g++), et le reste — comparaison, recherche d'un caractère — est écrit ici.
C_SERVER_RUNTIME = r"""
#ifdef __cplusplus
extern "C" {
#endif
extern int moodit_printf(const char *, ...) __asm__("printf");
extern int moodit_fflush(void *) __asm__("fflush");
extern char *moodit_fgets(char *, int, void *) __asm__("fgets");
extern long moodit_strtol(const char *, char **, int) __asm__("strtol");
extern double moodit_strtod(const char *, char **) __asm__("strtod");
extern void *moodit_realloc(void *, __SIZE_TYPE__) __asm__("realloc");
extern void *moodit_stdin __asm__("stdin");
extern void *moodit_stdout __asm__("stdout");
#ifdef __cplusplus
}
#endif

/* Ligne de longueur QUELCONQUE (cf. moodit_lit_ligne du noteur, C_RUNTIME) : une requete longue
   n'est plus coupee en deux. */
static char *moodit_ligne;
static long moodit_lcap;
static char *moodit_reste;

static char *moodit_lit_ligne(void) {
    long moodit_lu = 0;
    if (!moodit_ligne) {
        moodit_lcap = 8192;
        moodit_ligne = (char *) moodit_realloc(0, (__SIZE_TYPE__) moodit_lcap);
        if (!moodit_ligne) { return 0; }
    }
    for (;;) {
        moodit_ligne[moodit_lcap - 1] = 1;
        if (!moodit_fgets(moodit_ligne + moodit_lu, (int) (moodit_lcap - moodit_lu), moodit_stdin)) {
            return moodit_lu ? moodit_ligne : 0;
        }
        if (moodit_ligne[moodit_lcap - 1] != 0 || moodit_ligne[moodit_lcap - 2] == '\n'
                || moodit_lcap >= (1L << 28)) {
            return moodit_ligne;
        }
        moodit_lu = moodit_lcap - 1;
        char *moodit_plus = (char *) moodit_realloc(moodit_ligne, (__SIZE_TYPE__) moodit_lcap * 2);
        if (!moodit_plus) { return moodit_ligne; }
        moodit_ligne = moodit_plus;
        moodit_lcap *= 2;
    }
}

static int moodit_egal(const char *moodit_x, const char *moodit_y) {
    while (*moodit_x && *moodit_x == *moodit_y) { moodit_x++; moodit_y++; }
    return *moodit_x == *moodit_y;
}

static char *moodit_cherche(char *moodit_x, char moodit_c) {
    for (; *moodit_x; moodit_x++) { if (*moodit_x == moodit_c) { return moodit_x; } }
    return 0;
}

static int moodit_lit_int(const char *moodit_x) { return (int) moodit_strtol(moodit_x, 0, 10); }
static long moodit_lit_long(const char *moodit_x) { return moodit_strtol(moodit_x, 0, 10); }
static double moodit_lit_double(const char *moodit_x) { return moodit_strtod(moodit_x, 0); }

static const char *moodit_jeton(void) {
    if (!moodit_reste) { return "0"; }
    char *moodit_debut = moodit_reste;
    char *moodit_sep = moodit_cherche(moodit_debut, '|');
    if (moodit_sep) { *moodit_sep = 0; moodit_reste = moodit_sep + 1; } else { moodit_reste = 0; }
    return moodit_debut;
}
"""


# Symboles de la libc auxquels le serveur est LIÉ (étiquettes d'assembleur de C_SERVER_RUNTIME),
# et l'allocateur dont ils dépendent. Un code soumis qui DÉFINIT l'un d'eux au niveau du fichier
# le remplace à l'édition de liens pour tout le programme : le serveur écrirait ses réponses
# avec la `printf` de l'étudiant.
C_SERVER_SYMBOLS = ("printf", "fflush", "fgets", "strtol", "strtod", "realloc", "malloc", "calloc",
                    "free", "stdin", "stdout")


def c_symbols_defined_in_binary(nm_lines):
    """Symboles de C_SERVER_SYMBOLS que le BINAIRE du code soumis définit lui-même.

    FONCTION PURE (testée). `nm_lines` : la sortie de `nm --defined-only`, texte ou lignes. Le
    contrôle se fait sur le BINAIRE, pas sur le texte : lire la source refusait à tort une
    méthode `Pile::free`, un `using std::free;` ou une surcharge C++, et laissait passer un type
    de retour sur sa propre ligne, un bloc `extern "C"` ou un paramètre écrit par un alias de
    type. Une surcharge C++ et un membre de classe sont décorés (`_Z4freeP1N`) : ce n'est pas le
    nom. Un nom suivi d'une VERSION n'est celui de la libc que pour une DONNÉE
    (`B stdout@GLIBC_2.2.5`, copie de relocalisation) : un binaire lié dynamiquement ne définit
    aucune fonction de la libc, donc une fonction versionnée (`T free@@GLIBC_2.2.5`, directive
    `.symver`) vient du code soumis, comme un nom nu, local (`t`) ou global (`T`)."""
    if isinstance(nm_lines, str):
        nm_lines = nm_lines.splitlines()
    names = set()
    for line in nm_lines or ():
        parts = line.split()
        if len(parts) < 2:
            continue
        name, _, version = parts[-1].partition("@")
        if name in C_SERVER_SYMBOLS and (not version or parts[-2] in ("T", "t", "W", "w")):
            names.add(name)
    return [n for n in C_SERVER_SYMBOLS if n in names]


def c_binary_linked_symbols(code, expired, nm_out):
    """Symboles de la libc redéfinis, d'après un `nm` TERMINÉ. Testée.

    La sortie est lue EN ENTIER, ligne à ligne : relue par read_capped (tête + queue au-delà de
    64 Kio), une ligne coupée fabriquait un faux nom — `liste_free` devenait `free`, réponse
    honnête refusée — et une vraie redéfinition tombait dans le trou. Le fichier est écrit par
    le superviseur (pompe bornée), hors d'atteinte du code soumis. Si nm a échoué ou expiré, ou
    si sa sortie est illisible : aucun refus. Ce contrôle n'est qu'un diagnostic nommé, à la
    place d'un appel refusé ou d'un temps limite inexpliqué ; il ne protège pas le verdict."""
    if expired or code != 0:
        return []
    try:
        fd = os.open(nm_out, os.O_RDONLY | O_NO_LINK)
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return []
            return c_symbols_defined_in_binary(f)
    except OSError:
        return []


def c_server_source(methods, student_source):
    """Programme ÉTUDIANT C : son code (main renommé) + aiguillage typé. PURE (testée). (C++ :
    cpp_server_source.)

    Après le code soumis, le serveur n'emploie QUE des mots-clés, des noms `moodit_` et les
    noms des fonctions soumises (cf. C_SERVER_RUNTIME)."""
    branches = []
    for ret, ident, types in methods:
        reads = []
        for i, t in enumerate(types):
            reads.append("        %s moodit_a%d = %s(moodit_jeton());" % (t, i, C_SERVER_READ[t]))
        # Locales et paramètres PRÉFIXÉS `moodit_` : en C comme en C++, un paramètre masque une
        # fonction du même nom. Avec `id`, `op`, `nom` et `a0`, une `int id(int x)` soumise
        # devenait un appel sur un `const char *` — le programme de l'étudiant ne compilait plus.
        args = ", ".join("moodit_a%d" % i for i in range(len(types)))
        branches.append("""    if (moodit_egal(moodit_op, "call") && moodit_egal(moodit_nom, "%s")) {
%s
        moodit_printf("\\n%%s|ok|%s\\n", moodit_id, (%s) %s%s(%s));
        moodit_fflush(moodit_stdout);
        return;
    }""" % (c_dispatch_key(ident, types), "\n".join(reads), C_TYPES[ret], ret, "", ident,
            args))
    return ("#define main __moodit_student_main\n"
            + (student_source or "")
            + "\n#undef main\n"
            + "".join("#undef %s\n" % word for word in C_SERVER_KEYWORDS)
            + C_SERVER_RUNTIME + r"""

/* Protocole : id|op|nom|args… — `op` vaut call. */
static void moodit_traite(const char *moodit_id, const char *moodit_op,
                          const char *moodit_nom) {
""" + "\n".join(branches) + "\n" + r"""
    moodit_printf("\n%s|err|fonction inconnue\n", moodit_id);
    moodit_fflush(moodit_stdout);
}

int main(void) {
    while (moodit_lit_ligne()) {
        char *moodit_fin = moodit_cherche(moodit_ligne, '\n');
        if (moodit_fin) { *moodit_fin = 0; }
        moodit_reste = moodit_ligne;
        const char *moodit_i = moodit_jeton();
        const char *moodit_o = moodit_jeton();
        const char *moodit_n = moodit_jeton();
        moodit_traite(moodit_i, moodit_o, moodit_n);
    }
    return 0;
}
""")


# ─────────────────── Rust : bouchon et aiguillage TYPÉS, protocole texte ───────────────────
# Pas de serde dans l'image (aucun réseau à la compilation) : même protocole texte que C.

# `fn` en debut de ligne OU apres `{`, `}`, `;` : `impl R { fn aire(&self) -> i32 { … } }` sur
# une seule ligne est du Rust valide, et l'ancre de debut de ligne seule ne voyait ni cette
# methode ni une seconde fonction sur la meme ligne — « aucune fonction exploitable » sur une
# reponse juste. Le niveau d'accolades (code_depths) ecarte ensuite les fonctions imbriquees.
# Restriction de visibilite BORNEE (`pub(crate)`, `pub(in chemin::du::module)`) et sans fin de
# ligne : sans borne, `;pub(` repete repartait de chaque `;` jusqu'au bout du texte — 8 s par
# cas pour 100 Ko.
# Attributs sur la ligne de la fonction (`#[inline] pub fn`) admis, bornés comme RUST_MAIN.
RUST_FN = re.compile(
    r"(?:^|(?<=[{};]))[ \t]*(?:#\[[^\]\n]{0,200}\][ \t]*){0,8}"
    r"(?:pub(?:\([^)\n]{0,80}\))?\s+)?(?:(?:const|unsafe)\s+){0,2}"
    r"fn\s+(\w+)\s*\(([^()]*)\)\s*->\s*([\w:]+)",
    re.M)
RUST_TYPES = {"i32": "i32", "i64": "i64", "f64": "f64", "bool": "bool", "String": "String"}


def rust_signatures(source):
    """Fonctions de PREMIER NIVEAU du code étudiant → [(retour, nom, [types])]. PURE (testée)."""
    depths = _closings(source)[0]  # mémoïsé : une passe par texte, pas une par fonction
    hits = []
    for hit in RUST_FN.finditer(source or ""):
        ident, params, ret = hit.group(1), hit.group(2), hit.group(3)
        if depths[hit.start(1)] != 0:
            continue    # fonction associée (impl) ou imbriquée : pas appelable au niveau module
        if ident == "main" or ret not in RUST_TYPES:
            continue
        types = []
        valid = True
        for param_group in [p.strip() for p in params.split(",") if p.strip()]:
            if ":" not in param_group:
                valid = False
                break
            t = param_group.split(":", 1)[1].strip()
            if t not in RUST_TYPES:
                valid = False
                break
            types.append(t)
        if valid:
            hits.append((ret, ident, types))
    return hits


# Attributs sur la même ligne (`#[derive(Debug)] struct R`) et visibilité restreinte
# (`pub(crate)`) admis : la structure était ignorée, 0 sur une réponse juste. Attributs bornés
# comme dans RUST_FN (8, sur la ligne de la structure) : `\s*` franchissait les fins de ligne, et
# 20 000 lignes `#[a]` faisaient relire tout le reste depuis chaque ligne — plus de 2 min par cas
# hors de tout délai, ici comme dans RUST_STRUCT_BODY et RUST_UNIT_STRUCT (revue #246).
RUST_STRUCT = re.compile(
    r"^[ \t]*(?:#\[[^\]\n]{0,200}\][ \t]*){0,8}(?:pub(?:\([^)\n]{0,80}\))?\s+)?struct\s+(\w+)", re.M)
# `impl Type {` et `impl Trait for Type {` (génériques tolérés) : les méthodes d'un trait
# implémenté s'appellent sur l'objet comme les autres. Groupes nommés : `trait` (le chemin du
# trait), `type`, et `kw` (le mot `impl`, dont la profondeur dit le premier niveau).
# Revue #246, formes légitimes qui valaient 0 :
# - trait désigné par un CHEMIN (`impl formes::Norme for Point`) : l'`impl` était ignoré ;
# - attributs sur la ligne (`#[allow(dead_code)] impl Point {`), bornés comme dans RUST_STRUCT ;
# - `impl` après `}` ou `;` sur la même ligne (`struct P { x: i32 } impl P {`), comme RUST_FN :
#   le premier niveau se juge par code_depths, pas par l'indentation.
# Chemin borné (8 segments) et sans fin de ligne, comme les autres motifs (temps linéaire).
RUST_IMPL = re.compile(
    r"(?:^|(?<=[{};]))[ \t]*(?:#\[[^\]\n]{0,200}\][ \t]*){0,8}(?:unsafe[ \t]+)?(?P<kw>impl)"
    r"(?:\s*<[^<>{};]*>)?\s+"
    r"(?:(?P<trait>(?:::)?(?:\w+::){0,8}\w+)(?:\s*<[^<>{};]*>)?\s+for\s+)?(?P<type>\w+)\s*\{",
    re.M)
# Module de premier niveau (`mod formes {`) : un trait désigné par `formes::Norme` y est joignable
# par `crate::formes::Norme`.
RUST_MOD = re.compile(
    r"^[ \t]*(?:#\[[^\]\n]{0,200}\][ \t]*){0,8}(?:pub(?:\([^)\n]{0,80}\))?\s+)?mod\s+(\w+)\s*\{", re.M)
# En-tête de trait borné (1 000 caractères) : sans borne, `trait a` répété sans accolade faisait
# lire tout le reste depuis chaque occurrence (temps quadratique, revue #246).
RUST_TRAIT = re.compile(r"^[ \t]*(?:pub(?:\([^)\n]{0,80}\))?\s+)?trait\s+(\w+)[^{};]{0,1000}\{", re.M)


def rust_impl_blocks(source):
    """Blocs `impl` et leurs fonctions DIRECTES → [(type, [(nom, params, retour)])], dans l'ordre
    du texte. FONCTION PURE (testee). Cf. _rust_impl_entries, qui garde aussi le trait."""
    return [(typ, functions) for typ, _, functions, _ in _rust_impl_entries(source)]


def _rust_trait_name(path):
    """Dernier segment d'un chemin de trait (`formes::Norme` → `Norme`). PURE."""
    return path.rsplit("::", 1)[-1] if path else path


def _rust_impl_entries(source):
    """Blocs `impl` → [(type, chemin du trait ou None, [(nom, params, retour)], relayable)], dans
    l'ordre du texte. FONCTION PURE (testee). `relayable` est faux pour un `impl` de trait que le
    serveur ne peut pas mettre en portée (cf. _rust_trait_resolutions) : ses méthodes n'y sont
    pas appelables.

    Une fonction imbriquee dans une methode n'est pas une methode du type : elle est ecartee par
    son niveau d'accolades, comme pour les fonctions libres.

    Les profondeurs et les `fn` sont lues UNE fois sur le texte entier, puis chaque bloc prend
    les siennes par dichotomie. Chaque bloc etait auparavant redecoupe et ses profondeurs
    recalculees : des `impl` ouverts sans etre fermes couvrent chacun tout le reste du fichier,
    donc le cout etait quadratique — 20 Ko de `impl A {` prenaient plus d'une minute par cas,
    avant toute compilation et hors de tout delai."""
    src_text = source or ""
    depths, _ = _closings(src_text)
    by_depth = {}        # profondeur -> (positions des noms, correspondances), ordre du texte
    for hit in RUST_FN.finditer(src_text):
        starts, hits = by_depth.setdefault(depths[hit.start(1)], ([], []))
        starts.append(hit.start(1))
        hits.append(hit)
    def direct_functions(begin):
        finish = block_end(src_text, begin)
        # A la profondeur du corps, entre l'accolade et sa fermeture : exactement les fonctions
        # directes de CE bloc (en sortir puis y revenir demanderait de le fermer).
        starts, hits = by_depth.get(depths[begin] + 1, ((), ()))
        low = bisect.bisect_right(starts, begin)
        high = bisect.bisect_left(starts, finish)
        return [h for h in hits[low:high] if h.end() <= finish]

    # Méthodes PAR DÉFAUT d'un trait (celles qui ont un corps) : un `impl Trait for Type` qui ne
    # les redéfinit pas les offre quand même sur l'objet.
    defaults = {}
    for trait in RUST_TRAIT.finditer(src_text):
        with_body = [h for h in direct_functions(trait.end() - 1)
                     if src_text[h.end():].lstrip().startswith("{")]
        defaults[trait.group(1)] = [(h.group(1), h.group(2), h.group(3)) for h in with_body]
    blocks = []
    # Méthodes par défaut REPORTÉES sur les `impl` : comme l'héritage, chaque `impl Trait for
    # Type` recopie celles du trait, et un trait de 2 000 méthodes implémenté par 2 000 types
    # en donnait des millions, avant toute compilation. Même borne que l'héritage (cf.
    # inherit_instance_methods), comptée sans regarder le harnais.
    inherited = 0
    rooted = rust_root_names(src_text)
    resolutions = _rust_trait_resolutions(src_text)
    for impl in RUST_IMPL.finditer(src_text):
        # `impl` de PREMIER NIVEAU seulement, comme les structures (rust_top_level) : celui d'un
        # type de module ou de corps de fonction n'est pas joignable par `crate::Type`.
        # Profondeur du MOT `impl` (groupe `kw`) : un attribut sur la ligne peut contenir le texte
        # « impl » et fausser une recherche du mot.
        if depths[impl.start("kw")] != 0 and impl.group("type") not in rooted:
            continue
        hits = direct_functions(impl.end() - 1)
        # `impl` PROPRE d'un type de MODULE : le serveur (`mod moodit_srv`) n'en voit que les
        # fonctions `pub` / `pub(crate)` — une aide privée (`fn carre_x(&self)`) relayée faisait
        # refuser tout le serveur (E0624). Celles d'un `impl Trait` suivent la visibilité du
        # trait (cf. _rust_trait_resolutions).
        # `pub(super)` / `pub(in super)` ne valent que dans un module de PREMIER niveau
        # (profondeur 1) : ils y remontent à la racine, que voit `moodit_srv`.
        if depths[impl.start("kw")] != 0 and not impl.group("trait"):
            visible = RUST_ROOT_VISIBLE if depths[impl.start("kw")] == 1 else RUST_CRATE_VISIBLE
            hits = [h for h in hits
                    if re.search(visible + r"\s+(?:(?:const|unsafe)\s+){0,2}fn\b", h.group(0))]
        functions = [(h.group(1), h.group(2), h.group(3)) for h in hits]
        declared = {f[0] for f in functions}
        added = [f for f in defaults.get(_rust_trait_name(impl.group("trait")), [])
                 if f[0] not in declared]
        inherited += len(added)
        if inherited > MAX_INHERITED_METHODS:
            raise SubmissionRefused(
                "Traits trop étendus pour la notation : les méthodes par défaut reportées sur "
                "les `impl` dépassent %d, toutes implémentations confondues. Réduisez le nombre "
                "de méthodes par défaut ou d'implémentations." % MAX_INHERITED_METHODS)
        functions += added
        trait = re.sub(r"\s+", "", impl.group("trait")) if impl.group("trait") else None
        relayable = trait is None or resolutions[impl.start("kw")][1]
        blocks.append((impl.group("type"), trait, functions, relayable))
    return blocks


# Visibilités qui laissent `mod moodit_srv` (enfant de la racine) voir un élément de module :
# `pub`, `pub(crate)` et `pub(in crate)` partout ; `pub(super)` et `pub(in super)` seulement
# depuis un module de premier niveau, d'où ils remontent à la racine.
RUST_CRATE_VISIBLE = r"\bpub(?:\(\s*(?:crate|in\s+crate)\s*\))?"
RUST_ROOT_VISIBLE = r"\bpub(?:\(\s*(?:crate|super|in\s+(?:crate|super))\s*\))?"

MAX_RUST_MODULE_DEPTH = 32


def _rust_module_paths(src_text, depths, positions):
    """Chemin des modules (`mod a { mod b {` → ("a", "b")) qui contiennent chaque position, si
    elle est DIRECTEMENT dans ces modules (pas dans un corps de fonction) ; None sinon. PURE.

    Un seul balayage dans l'ordre du texte, avec une pile de modules ouverts : chercher les
    modules englobants de chaque position serait quadratique sur des milliers de `mod`.
    Au-delà de MAX_RUST_MODULE_DEPTH modules imbriqués, le chemin vaut None (trait non
    importable, donc non relayé) : recopier une pile de n modules à chaque position coûterait
    n²/2 en temps et en mémoire (revue #246 : 14 000 `mod a{` imbriqués → 17 s et 800 Mo par
    cas). Aucun exercice n'imbrique autant de modules."""
    events = [(m.end() - 1, 0, m) for m in RUST_MOD.finditer(src_text)]
    events += [(pos, 1, None) for pos in positions]
    events.sort(key=lambda e: (e[0], e[1]))
    stack = []                             # (fin du bloc, nom)
    paths = {}
    for pos, kind, mod in events:
        while stack and stack[-1][0] < pos:
            stack.pop()
        if kind == 0:
            stack.append((block_end(src_text, pos), mod.group(1)))
        else:
            if depths[pos] != len(stack) or len(stack) > MAX_RUST_MODULE_DEPTH:
                paths[pos] = None
            else:
                paths[pos] = tuple(name for _, name in stack)
    return paths


def _rust_trait_resolutions(src_text):
    """Pour chaque `impl Trait for Type` (clé : position du mot `impl`) → (chemin à importer
    depuis la racine ou None, méthodes relayables). FONCTION PURE (testée via
    rust_implemented_traits et rust_object_api).

    Le serveur vit dans un module à part : une méthode de trait ne s'y appelle que si le trait
    y est en portée, donc importable par `use crate::<chemin> as _;`. Une seule décision pour
    l'import ET pour le relais (revue #246) : `impl super::Norme for P` dans `mod geo` était
    relayé sans être importé, et le serveur entier était refusé par rustc (E0599) — même pour
    un harnais qui n'appelait qu'une méthode inhérente. Désormais :
    - un chemin relatif (`self::`, `super::`, ou un nom/chemin écrit dans un module) est résolu
      depuis le module de l'`impl`, et importé si le trait y est déclaré et visible de la racine
      (`pub`, modules intermédiaires `pub`) ;
    - restent les règles d'avant (nom de premier niveau, nom amené par `use`, `crate::…`) ;
    - un trait du code soumis qui n'est pas importable (privé dans son module, chemin `self::`
      ou `super::` qui ne se résout pas) : ses méthodes ne sont PAS relayées, le reste du type
      l'est ;
    - un trait étranger nommé seul (`From`, `Default`, du prélude) : pas d'import, relais comme
      avant (il est en portée partout)."""
    depths, _ = _closings(src_text)
    impls = [m for m in RUST_IMPL.finditer(src_text) if m.group("trait")]
    traits = list(RUST_TRAIT.finditer(src_text))
    mods = list(RUST_MOD.finditer(src_text))
    paths = _rust_module_paths(src_text, depths, [m.start("kw") for m in impls]
                               + [t.start(1) for t in traits] + [m.start(1) for m in mods])
    top_level = {t.group(1) for t in traits if depths[t.start(1)] == 0}
    local_names = {t.group(1) for t in traits}
    modules = {m.group(1) for m in mods if depths[m.start(1)] == 0}
    rooted = rust_root_names(src_text)
    def public(match):
        return re.match(r"\s*(?:#\[[^\]\n]*\][ \t]*)*pub\b", match.group(0)) is not None
    declared = {}                          # chemin absolu du trait -> visible de la racine
    for t in traits:
        where = paths.get(t.start(1))
        if where is not None:
            declared[where + (t.group(1),)] = public(t) or not where
    public_mods = {paths[m.start(1)] + (m.group(1),) for m in mods
                   if paths.get(m.start(1)) is not None and public(m)}
    def visible(segments):
        if not declared.get(segments, False):
            return False
        return all(segments[:k] in public_mods for k in range(2, len(segments)))
    resolutions = {}
    for impl in impls:
        path = impl.group("trait")
        where = paths.get(impl.start("kw"))
        at_root = depths[impl.start("kw")] == 0
        relative = path.startswith(("self::", "super::"))
        found = None
        if path.startswith("::"):
            pass                           # chemin externe : jamais importé
        elif path.startswith("crate::"):
            found = path[len("crate::"):]
        else:
            segments = path.split("::")
            base = list(where) if where is not None else None
            while base is not None and segments and segments[0] in ("self", "super"):
                if segments.pop(0) == "super":
                    base = base[:-1] if base else None
            if base is not None and visible(tuple(base + segments)):
                found = "::".join(base + segments)
            elif at_root:
                rest = path[len("self::"):] if path.startswith("self::") else path
                head, sep, _ = rest.partition("::")
                if (head in top_level or head in rooted) if not sep else (head in modules or head in rooted):
                    found = rest
            elif base == [] and len(segments) == 1 and segments[0] in (top_level | rooted):
                found = segments[0]    # `super::Norme` d'un module de premier niveau
            elif not relative and path in top_level:
                # `impl` d'un module (type réexporté) qui nomme seul un trait de premier niveau :
                # importé comme avant (le module l'a amené par `use super::Forme;`).
                found = path
        local = relative or _rust_trait_name(path) in local_names
        resolutions[impl.start("kw")] = (found, found is not None or not local)
    return resolutions


def rust_implemented_traits(source):
    """Chemins, depuis la racine, des traits implémentés dans le code soumis et JOIGNABLES par
    `crate::…`. PURE (testée).

    Le serveur vit dans un module à part : une méthode de trait ne s'y appelle que si le trait est
    en portée. Ils y sont importés en `use crate::<chemin> as _;` (aucun nom ajouté). Joignable :
    - nom seul (`impl Norme for P`, `impl` de premier niveau) déclaré au premier niveau, ou amené
      à la racine par un `use` (`use formes::Norme;`) — revue #246 : seul le premier cas était
      importé, et `p.norme()` faisait refuser le serveur (E0599) sur une réponse juste ;
    - chemin (`impl formes::Norme for P`) dont le premier segment est un module de premier niveau
      ou un nom amené à la racine (`use std::fmt;` puis `fmt::Display`) ;
    - chemin absolu `crate::…`, d'où qu'il soit écrit. `self::` au premier niveau vaut `crate::` ;
    - chemin relatif à un module (`impl super::Norme for P` ou `impl self::T for P` dans
      `mod geo`), résolu depuis ce module (cf. _rust_trait_resolutions, qui décide aussi du
      relais de leurs méthodes).
    Un chemin externe (`::std::…`) n'est pas importé."""
    resolved = _rust_trait_resolutions(source or "")
    return sorted({found for found, _ in resolved.values() if found})


def rust_ambiguous_methods(source):
    """Méthodes AMBIGUËS → [(type, méthode, [traits])]. FONCTION PURE (testée).

    Deux traits qui déclarent la même méthode, implémentés par le même type, sans méthode
    inhérente de ce nom (qui, elle, aurait la priorité) : en Rust, `objet.m()` est refusé
    (E0034) dès que les deux traits sont en portée — c'est le cas dans le serveur, qui les
    importe tous. Revue #246 : le serveur appelait `objet.m()` et ne compilait pas, « Échec de
    compilation » sur une réponse juste. Ces méthodes ne sont pas relayées (rust_object_api), et
    un harnais qui les appelle est refusé avec un message qui les nomme (run_rust_rpc)."""
    return _rust_ambiguous(_rust_impl_entries(source))


def _rust_trait_collisions(entries):
    """(méthodes AMBIGUËS [(type, nom, [traits distincts])], méthodes d'un même trait implémenté
    plusieurs fois {(type, nom)}) sur des blocs déjà lus (_rust_impl_entries). PURE (testée).

    Seuls les `impl` relayables comptent : un trait que le serveur ne met pas en portée n'y rend
    rien ambigu. Revue #246 : `impl From<i32> for P` et `impl From<f64> for P` comptaient pour
    deux traits (`From`, `From`), et le cas était refusé « méthode ambiguë » à tort. Un même
    trait générique implémenté plusieurs fois n'est pas une ambiguïté E0034 entre traits, mais
    `P::from(x)` ne se relaie pas sans annotation de type : la méthode est seulement écartée."""
    inherent = {}                          # type -> noms des fonctions inhérentes
    from_traits = {}                       # (type, nom) -> chemins des traits, ordre du texte
    for typ, trait, functions, relayable in entries:
        if not relayable:
            continue
        for ident, _, _ in functions:
            if trait is None:
                inherent.setdefault(typ, set()).add(ident)
            else:
                from_traits.setdefault((typ, ident), []).append(trait)
    ambiguous, repeated = [], set()
    for (typ, ident), traits in from_traits.items():
        if len(traits) < 2 or ident in inherent.get(typ, ()):
            continue
        distinct = list(dict.fromkeys(traits))
        if len(distinct) > 1:
            ambiguous.append((typ, ident, distinct))
        else:
            repeated.add((typ, ident))
    return ambiguous, repeated


def _rust_ambiguous(entries):
    """Cf. rust_ambiguous_methods, sur des blocs déjà lus (_rust_impl_entries). PURE."""
    return _rust_trait_collisions(entries)[0]


def check_rust_ambiguous_calls(source, harness):
    """Refuse (SubmissionRefused) un cas dont le harnais appelle une méthode AMBIGUË du code
    soumis (rust_ambiguous_methods). FONCTION PURE (testée).

    Non relayée, elle manquerait au bouchon et le cas sortirait « Le harnais ne compile pas »,
    sans dire pourquoi. Un harnais qui ne l'appelle pas est noté normalement. Appel par point
    (`p.m(`) ou par chemin sur le type ou l'un des traits (`<P as A>::m(`, `A::m(`, `P::m(`) :
    aucun n'existe dans le bouchon. Cherché dans le harnais BLANCHI (sans commentaires ni
    chaînes), et un chemin sur un AUTRE type (`String::from("a")`) ne compte pas (revue #246 :
    il faisait refuser à tort)."""
    code = blank_code(harness or "", rust=True)
    for typ, ident, traits in rust_ambiguous_methods(source):
        owners = "|".join(re.escape(n) for n in [typ] + [_rust_trait_name(t) for t in traits])
        pattern = r"(?:\.|(?:\b(?:%s)\s*|>)::)\s*%s\s*\(" % (owners, re.escape(ident))
        if re.search(pattern, code):
            raise SubmissionRefused(
                "Méthode ambiguë : `%s` de `%s` est déclarée par plusieurs traits implémentés "
                "par ce type (%s). En Rust, l'appel `objet.%s()` est alors refusé (E0034) et la "
                "notation ne peut pas choisir l'un des traits à votre place. Donnez à cette "
                "méthode un nom distinct dans chaque trait, ou définissez-la directement dans "
                "un `impl %s { … }`." % (ident, typ, ", ".join("`%s`" % t for t in traits),
                                          ident, typ))


def rust_send_args(types):
    """Serialisation des arguments Rust sur le fil. FONCTION PURE (testee).

    Une chaine part en HEXADECIMAL : le protocole est a champs separes par « | » et a une ligne
    par message, donc un « | » ou un saut de ligne dans la valeur decalait tout l'appel, et une
    reponse JUSTE etait notee fausse."""
    return "".join(
        ' + "|" + &moodit_hexe(&a%d)' % i if t == "String" else ' + "|" + &a%d.to_string()' % i
        for i, t in enumerate(types))


RUST_CONV = {"i32": "%s.parse::<i32>().unwrap_or_default()",
             "i64": "%s.parse::<i64>().unwrap_or_default()",
             "f64": "%s.parse::<f64>().unwrap_or_default()",
             "bool": "%s.parse::<bool>().unwrap_or_default()",
             "String": "moodit_dehexe(%s)"}
# Lecture STRICTE côté NOTEUR d'une valeur rendue par le serveur de l'étudiant (retour de
# méthode, champ capturé) : `unwrap_or_default` lisait `"faux"` (méthode soumise qui rend
# String au lieu de l'i32 de l'énoncé) comme 0, et `valeur() == 0` réussissait sur un code faux.
# Arrêt du noteur : le cas échoue, la contre-vérification directe tranche (comme en Go).
RUST_READ = {t: v.replace("unwrap_or_default()", 'expect("[MOODIT] valeur illisible")')
             for t, v in RUST_CONV.items()}


def _rust_param_types(params):
    """(prend `self`, types des autres paramètres) d'une fonction Rust ; types None si elle
    n'est pas proxifiable. FONCTION PURE (testée via rust_object_api).

    Seul un EMPRUNT (`&self`, `&mut self`, `&'a self`) se proxifie : le serveur appelle la
    méthode sur l'objet resté dans sa table (`moodit_t[h].f()`), qu'il ne peut pas déplacer.
    Une méthode qui CONSOMME `self` (`fn en_texte(self)`) faisait refuser tout le serveur par
    rustc (E0507), même si le harnais ne l'appelait pas."""
    pieces = [p.strip() for p in params.split(",") if p.strip()]
    takes_self = bool(pieces) and pieces[0].endswith("self")
    if takes_self and not pieces[0].replace(" ", "").startswith("&"):
        return takes_self, None
    types = []
    for param_group in (pieces[1:] if takes_self else pieces):
        if ":" not in param_group or param_group.split(":", 1)[1].strip() not in RUST_TYPES:
            return takes_self, None
        types.append(param_group.split(":", 1)[1].strip())
    return takes_self, types


RUST_ROOT_USE = re.compile(
    r"^[ \t]*(?:pub(?:\([^)\n]{0,80}\))?\s+)?use\s+[\w:]{1,400}::(?:(\w+)|\{([\w\s,]{0,2000})\})\s*;",
    re.M)


def rust_root_names(source):
    """Noms amenés à la RACINE du crate par un `use` de premier niveau (`use geo::Point;`,
    `pub use geo::{Point, Carre};`). FONCTION PURE (testée). Un `as` ou un glob n'en amène pas
    ici : la structure reste alors non relayée, comme avant."""
    src_text = source or ""
    depths = _closings(src_text)[0]  # mémoïsé : une passe par texte, pas une par fonction
    names = set()
    for m in RUST_ROOT_USE.finditer(src_text):
        if depths[m.start()] != 0:
            continue
        if m.group(1):
            names.add(m.group(1))
        else:
            names.update(n.strip() for n in m.group(2).split(",") if n.strip().isidentifier())
    return names


def rust_top_level(pattern, source):
    """Correspondances de `pattern` joignables par `crate::Nom` : au PREMIER NIVEAU du code, ou
    dans un module dont un `use` de premier niveau amène le nom à la racine. PURE (testée).

    Une structure déclarée dans un `mod` ou un corps de fonction, sans `use` qui la remonte,
    n'est pas `crate::Type` : relayée, elle faisait refuser le serveur par rustc (E0412) sur une
    réponse juste, et deux `Node` de deux modules fusionnaient leurs méthodes en un seul bouchon
    (revue #246). Réexportée (`pub use geo::Point;`), elle l'est : l'écarter notait 0 une
    réponse juste qui passait avant ce filtre."""
    src_text = source or ""
    depths = _closings(src_text)[0]  # mémoïsé : une passe par texte, pas une par fonction
    rooted = rust_root_names(src_text)
    # Nom remonté mais déclaré en structure dans PLUSIEURS modules (`a::Point`, `b::Point`) : le
    # `use` n'en remonte qu'un, et les retenir tous fusionnait leurs champs et méthodes en un
    # bouchon que rustc refusait. Ambigu, donc non relayé (comme un nom non remonté).
    nested = collections.Counter(m.group(1) for m in RUST_STRUCT.finditer(src_text)
                                 if depths[m.start(1)] != 0)
    rooted -= {name for name, count in nested.items() if count > 1}
    return [m for m in pattern.finditer(src_text)
            if depths[m.start(1)] == 0 or m.group(1) in rooted]


def rust_object_api(source):
    """API OBJET Rust → [(type, [(ctor, [types])], [(retour, méthode, [types])])]. PURE (testée).

    Un `impl` est découpé par appariement d'accolades : une fonction associée qui RENVOIE le type
    est un constructeur (`Rectangle::new`), une fonction qui prend `&self` est une méthode."""
    src_text = source or ""
    structs = {m.group(1) for m in rust_top_level(RUST_STRUCT, src_text)}
    by_type = {}                           # type -> (ctors, methodes), ordre d'apparition
    captured = rust_capture_fields(src_text)   # UNE fois : relu dans la boucle, c'etait quadratique
    parsed = {}                            # liste de paramètres -> _rust_param_types
    entries = _rust_impl_entries(src_text)
    # Méthode de deux traits à la fois (E0034 sur `objet.m()`) : non relayée, cf.
    # rust_ambiguous_methods. Le reste du type l'est, la réponse reste notable.
    # Méthode d'un trait implémenté plusieurs fois (`From<i32>`, `From<f64>`) : écartée aussi.
    # Trait que le serveur ne peut pas mettre en portée : ses méthodes ne sont pas relayées
    # (cf. _rust_trait_resolutions), elles y feraient refuser tout le serveur (E0599).
    collisions, repeated = _rust_trait_collisions(entries)
    ambiguous = {(typ, ident) for typ, ident, _ in collisions} | repeated
    for typ, _, functions, relayable in entries:
        if typ not in structs or not relayable:
            continue
        # Plusieurs blocs `impl` pour le meme type se CUMULENT : le constructeur d'un premier
        # bloc etait perdu quand les methodes venaient d'un second.
        ctors, method_list = by_type.setdefault(typ, ([], []))
        for ident, params, ret in functions:
            if (typ, ident) in ambiguous:
                continue
            # Lu UNE fois par liste de paramètres : une méthode par défaut d'un trait est la même
            # chaîne dans chaque `impl` qui la reçoit, et la relire à chaque fois coûtait 70 s
            # (une méthode de 4 000 paramètres reportée sur 1 500 types).
            if params not in parsed:
                parsed[params] = _rust_param_types(params)
            takes_self, types = parsed[params]
            if types is None:
                continue
            # `-> Self` est la forme du Rust Book : c'est le meme constructeur que `-> Type`.
            if not takes_self and ret in (typ, "Self"):
                ctors.append((ident, types))
            elif takes_self and ret in RUST_TYPES:
                method_list.append((ret, ident, types))
    result = []
    for typ, (ctors, method_list) in by_type.items():
        if method_list and (ctors or typ in captured):
            result.append((typ, ctors, dedupe_signatures(method_list)))
    check_field_copies(result, captured)
    return result


RUST_STRUCT_BODY = re.compile(
    r"^[ \t]*(?:#\[[^\]\n]{0,200}\][ \t]*){0,8}(?:pub(?:\([^)\n]{0,80}\))?\s+)?struct\s+(\w+)\s*\{([^{}]*)\}",
    re.M | re.S)
RUST_UNIT_STRUCT = re.compile(
    r"^[ \t]*(?:#\[[^\]\n]{0,200}\][ \t]*){0,8}(?:pub(?:\([^)\n]{0,80}\))?\s+)?struct\s+(\w+)\s*;", re.M)


def rust_struct_fields(source):
    """Champs des structures du code étudiant → {type: [(champ, type)]}. PURE (testée).

    Comme en Go, l'idiome Rust d'une structure sans `new` est le LITTÉRAL À CHAMPS NOMMÉS
    (`Rectangle { largeur: 3, hauteur: 4 }`) : c'est la forme qu'écrivent les profs, donc celle
    qu'il faut savoir proxifier."""
    field_list = {}
    depths = _closings(source or "")[0]  # mémoïsé : une passe par texte, pas une par fonction
    for match in rust_top_level(RUST_STRUCT_BODY, source):
        typ, body = match.groups()
        # Structure d'un MODULE (remontée par `use geo::Point;`) : le serveur, dans
        # `mod moodit_srv`, ne voit que ses champs `pub` / `pub(crate)` — un champ privé (forme
        # encapsulée du Rust Book) faisait refuser le serveur (E0451). Sinon : pas de capture,
        # le type passe par la poignée de son constructeur.
        nested = depths[match.start(1)] != 0
        entries = []
        for param_group in body.split(","):
            bare_line = param_group.split("//")[0].strip()
            if not bare_line:
                continue
            if ":" not in bare_line:
                entries = None
                break
            ident, type_ = (m.strip() for m in bare_line.split(":", 1))
            if nested and not re.match(
                    (RUST_ROOT_VISIBLE if depths[match.start(1)] == 1 else RUST_CRATE_VISIBLE)
                    + r"\s", ident):
                entries = None
                break
            # `pub largeur: i32` (et `pub(crate) ...`) : la visibilite ne fait pas partie du nom —
            # sans ce retrait, « pub largeur » etait refuse et la structure entiere perdue.
            ident = re.sub(r"^pub(\([^)]*\))?\s+", "", ident)
            if type_ not in RUST_TYPES or not ident.isidentifier():
                entries = None
                break
            entries.append((ident, type_))
        # Structure SANS CHAMP (`struct Calculatrice {}`) : capturable aussi, cf. plus bas.
        if entries is not None:
            field_list[typ] = entries
    # Structure UNITE (`struct Calculatrice;`) : sans elle, un type sans champ ni fonction
    # constructrice n'etait pas proxifie, et la question n'etait pas notable.
    for typ in (m.group(1) for m in rust_top_level(RUST_UNIT_STRUCT, source)):
        field_list.setdefault(typ, [])
    return field_list


def rust_mut_receivers(source):
    """Types dont au moins une méthode prend `&mut self`. FONCTION PURE (testée).

    Pendant de `go_pointer_methods` : une telle méthode peut modifier l'objet, et la
    capture de champs le reconstruit à chaque appel — la modification serait perdue EN SILENCE,
    donc un verdict faux sans diagnostic. Ces types passent par la poignée d'un constructeur."""
    mutants = set()
    for typ, functions in rust_impl_blocks(source):
        for _, params, _ in functions:
            # La tête SEULE, sans copier la suite (ni `split` ni `partition`) : une méthode par
            # défaut de milliers de paramètres reportée sur des milliers d'`impl` était recopiée
            # à chaque fois.
            comma = params.find(",") if params else -1
            first_item = (params[:comma] if comma >= 0 else params or "").strip()
            if first_item.replace(" ", "").startswith("&mutself"):
                mutants.add(typ)
    return mutants


def rust_capture_fields(source):
    """Champs CAPTURABLES : ceux des structures sans méthode `&mut self`. PURE (testée).

    Décision prise ICI et nulle part ailleurs, comme `go_capture_fields` : bouchon, aiguillage et
    lecture d'API doivent s'accorder."""
    mutants = rust_mut_receivers(source)
    return {t: f for t, f in rust_struct_fields(source).items() if t not in mutants}


def rust_object_stub(obj_list, field_list=None):
    """Bouchons OBJET Rust : littéral à champs capturés ou poignée, et méthodes relayées.

    FONCTION PURE (testée). Champs tous marshalables → le bouchon les MIROITE et la méthode
    construit l'objet CHEZ l'étudiant au moment de l'appel ; sinon, poignée d'un constructeur."""
    field_list = field_list or {}
    pieces = []
    for typ, ctors, method_list in obj_list:
        if typ in field_list:
            # Sans champ : structure UNITE, que le harnais peut écrire `T` comme `T {}` — les
            # deux formes sont valides pour elle, quelle que soit celle de l'étudiant.
            declaration = ("struct %s {\n%s\n}" % (
                typ, "\n".join("    %s: %s," % (n, t) for n, t in field_list[typ]))
                if field_list[typ] else "struct %s;" % typ)
            # Les champs suivent la MÊME sérialisation que les arguments : le lecteur d'en face
            # déhexe, donc un champ String envoyé en clair revenait mutilé (une valeur commençant
            # par « H » surtout), et une réponse juste était notée fausse.
            send_fields = "".join(
                ' + "|" + &moodit_hexe(&self.%s)' % n if t == "String"
                else ' + "|" + &self.%s.to_string()' % n
                for n, t in field_list[typ])
            body = []
            # Une fonction associée CONSTRUCTRICE (Rectangle::new) reste proxifiée : elle
            # s'exécute chez l'étudiant et le bouchon relit les champs de son résultat.
            for ident, types in ctors:
                params = ", ".join("a%d: %s" % (i, t) for i, t in enumerate(types))
                send_args = rust_send_args(types)
                # Locales PRÉFIXÉES : nommées comme les champs, un champ `parts` masquait
                # l'itérateur dont les champs suivants sont lus.
                reads = "\n".join(
                    "        let moodit_c_%s = %s;"
                    % (n, RUST_READ[t] % 'parts.next().unwrap_or("")')
                    for n, t in field_list[typ])
                literal = ", ".join("%s: moodit_c_%s" % (n, n) for n, _ in field_list[typ])
                body.append('''    fn %s(%s) -> %s {
        let id = moodit_id();
        let brut = moodit_appel(&id, &(id.clone() + "|new|%s::%s"%s));
        let mut parts = brut.split('|');
%s
        %s { %s }
    }''' % (ident, params, typ, typ, ident, send_args, reads, typ, literal))
            for ret, ident, types in method_list:
                params = ", ".join(["&self"] + ["a%d: %s" % (i, t) for i, t in enumerate(types)])
                send_args = rust_send_args(types)
                parse = ("moodit_dehexe(brut.as_str())" if ret == "String"
                         else "brut.parse::<%s>().expect(\"[MOODIT] valeur illisible\")" % ret)
                body.append('''    fn %s(%s) -> %s {
        let cid = moodit_id();
        let h = moodit_appel(&cid, &(cid.clone() + "|new|%s"%s));
        let id = moodit_id();
        let requete = id.clone() + "|method|%s.%s|" + &h%s;
        let brut = moodit_appel(&id, &requete);
        %s
    }''' % (ident, params, ret, typ, send_fields, typ, ident, send_args, parse))
            pieces.append("%s\n\nimpl %s {\n%s\n}"
                            % (declaration, typ, "\n\n".join(body)))
            continue
        body = []
        for ident, types in ctors:
            params = ", ".join("a%d: %s" % (i, t) for i, t in enumerate(types))
            send_args = rust_send_args(types)
            body.append('''    fn %s(%s) -> %s {
        let id = moodit_id();
        let requete = id.clone() + "|new|%s::%s"%s;
        %s { __h: moodit_appel(&id, &requete).parse::<i64>().expect("[MOODIT] poignée illisible") }
    }''' % (ident, params, typ, typ, ident, send_args, typ))
        for ret, ident, types in method_list:
            params = ", ".join(["&self"] + ["a%d: %s" % (i, t) for i, t in enumerate(types)])
            send_args = rust_send_args(types)
            parse = ("moodit_dehexe(brut.as_str())" if ret == "String"
                     else "brut.parse::<%s>().expect(\"[MOODIT] valeur illisible\")" % ret)
            # Ordre du protocole, commun à tous les langages à protocole texte :
            #   id|op|nom|poignée|args…   (la poignée ne vaut que pour `method`)
            body.append('''    fn %s(%s) -> %s {
        let id = moodit_id();
        let requete = id.clone() + "|method|%s.%s|" + &self.__h.to_string()%s;
        let brut = moodit_appel(&id, &requete);
        %s
    }''' % (ident, params, ret, typ, ident, send_args, parse))
        pieces.append("struct %s {\n    __h: i64,\n}\n\nimpl %s {\n%s\n}"
                        % (typ, typ, "\n\n".join(body)))
    return "\n\n".join(pieces)


def rust_object_dispatch(obj_list, field_list=None):
    """Aiguillage OBJET côté étudiant : une pile PAR TYPE, pas d'unsafe. PURE (testée).

    Un type à champs capturés se construit par son littéral, comme l'écrirait l'étudiant ; la clé
    `new` porte alors le NOM DU TYPE et non celui d'un constructeur. Une fonction constructrice a
    pour clé `new|Type::fonction` : avec le seul nom de la fonction, deux types dotés chacun d'un
    `fn new` partageaient le bras `"new|new"`, et le second construisait un objet du premier."""
    field_list = field_list or {}
    stacks, branches = [], []
    for rank, (typ, ctors, method_list) in enumerate(obj_list):
        # Pile nommée par son RANG, jamais d'après le type : `moodit_<type en minuscules>`
        # confondait `Point` et `POINT` (deux piles du même nom, E0308) et une struct `Hexe`
        # masquait la fonction `moodit_hexe` du serveur (E0618) — « Échec de compilation »
        # d'un code valide.
        stack = "moodit_pile_%d" % rank
        # `crate::` : l'aiguillage vit dans le module du serveur (cf. rust_server_source).
        stacks.append("    let mut %s: Vec<crate::%s> = Vec::new();" % (stack, typ))
        if typ in field_list:
            # Locales PRÉFIXÉES : nommées comme les champs, un champ `id` ou `args` (banal)
            # masquait la locale du serveur du même nom — la réponse partait avec la valeur du
            # champ à la place de l'identifiant de la requête, ou le programme ne compilait pas.
            reads = "\n".join(
                '                let moodit_c_%s = %s;'
                % (n, RUST_CONV[t] % 'args.next().unwrap_or("")')
                for n, t in field_list[typ])
            literal = "crate::%s { %s }" % (typ, ", ".join("%s: moodit_c_%s" % (n, n)
                                                    for n, _ in field_list[typ]))
            branches.append('''            "new|%s" => {
%s
                %s.push(%s);
                format!("{}|ok|{}", id, %s.len() - 1)
            }''' % (typ, reads, stack, literal, stack))
            for ident, types in ctors:
                read_args = "\n".join(
                    '                let a%d = %s;'
                    % (i, RUST_CONV[t] % 'args.next().unwrap_or("")')
                    for i, t in enumerate(types))
                call_expr = "crate::%s::%s(%s)" % (typ, ident,
                                                   ", ".join("a%d" % i for i in range(len(types))))
                rets = "".join(
                    '                                + "|" + &moodit_hexe(&moodit_cree.%s)' % n
                    if t == "String"
                    else '                                + "|" + &moodit_cree.%s.to_string()' % n
                    for n, t in field_list[typ])
                branches.append('''            "new|%s::%s" => {
%s
                let moodit_cree = %s;
                format!("{}|ok", id)
%s
            }''' % (typ, ident, read_args, call_expr, rets))
        else:
            # Sans capture de champs, le constructeur rend une POIGNÉE. Les deux formes étaient
            # émises pour un type à champs capturés : le second bras, inatteignable, valait un
            # avertissement `unreachable_patterns` à la compilation.
            for ident, types in ctors:
                reads = "\n".join(
                    '                let a%d = %s;'
                    % (i, RUST_CONV[t] % 'args.next().unwrap_or("")')
                    for i, t in enumerate(types))
                call_expr = "crate::%s::%s(%s)" % (typ, ident,
                                                   ", ".join("a%d" % i for i in range(len(types))))
                branches.append('''            "new|%s::%s" => {
%s
                %s.push(%s);
                format!("{}|ok|{}", id, %s.len() - 1)
            }''' % (typ, ident, reads, stack, call_expr, stack))
        for ret, ident, types in method_list:
            # Les arguments de la méthode doivent être LUS et TRANSMIS : sans cela, le bouchon du
            # noteur les envoyait, l'appel généré ici était à vide, et rustc refusait le programme
            # de l'étudiant — « Échec de compilation » sur du code qu'il n'avait pas écrit.
            read_m = "\n".join(
                '                let a%d = %s;' % (i, RUST_CONV[t] % 'args.next().unwrap_or("")')
                for i, t in enumerate(types))
            pass_item = ", ".join("a%d" % i for i in range(len(types)))
            call_expr_m = "%s[h].%s(%s)" % (stack, ident, pass_item)
            if ret == "String":
                call_expr_m = "moodit_hexe(&%s)" % call_expr_m
            branches.append('''            "method|%s.%s" => {
                let h = args.next().unwrap_or("0").parse::<usize>().unwrap_or(0);
%s
                format!("{}|ok|{}", id, %s)
            }''' % (typ, ident, read_m, call_expr_m))
    return "\n".join(stacks), "\n".join(branches)


def rust_grader_source(methods, harness_code, nonce, obj_list=(), field_list=None):
    """Programme NOTEUR Rust : bouchons typés + harnais booléen + nonce. PURE (testée)."""
    stubs = []
    for ret, ident, types in methods:
        params = ", ".join("a%d: %s" % (i, t) for i, t in enumerate(types))
        # Un raccourci « un seul argument » court-circuitait la sérialisation typée, donc
        # l'encodage des chaînes : `copie("a|b")` partait brut et décalait tout l'appel.
        body = rust_send_args(types).replace(' + "|" + ', "", 1) or '""'
        parse = "moodit_dehexe(&brut)" if ret == "String" else "brut.parse::<%s>().unwrap()" % ret
        args = (" + \"|\" + " + body) if types else ""
        stubs.append('''fn %s(%s) -> %s {
    let id = moodit_id();
    let requete = id.clone() + "|call|%s"%s;
    let brut = moodit_appel(&id, &requete);
    %s
}''' % (ident, params, ret, ident, args, parse))
    return '''// MODULE A PART pour le runtime : les bouchons portent, a la racine, les noms choisis par
// l'etudiant (fonctions, types). Un module enfant ne voit aucun nom de la racine sans le nommer :
// une `fn Ok`, une `struct Vec` ou une `struct String` soumises n'y prennent la place de rien.
mod moodit_rt {

use std::io::{BufRead as MooditBufRead, Write as MooditWrite};

pub fn moodit_hexe(s: &str) -> String {
    // Chaine → HEXADECIMAL : le fil est a champs separes par « | », une ligne par message.
    let mut sortie = String::from("H");
    for octet in s.as_bytes() {
        sortie.push_str(&format!("{:02x}", octet));
    }
    sortie
}

pub fn moodit_dehexe(v: &str) -> String {
    let v = v.trim();
    if !v.starts_with('H') {
        return v.to_string();
    }
    let mut octets = Vec::new();
    let chiffres: Vec<char> = v.chars().skip(1).collect();
    let mut i = 0;
    while i + 1 < chiffres.len() {
        let paire: String = chiffres[i..i + 2].iter().collect();
        octets.push(u8::from_str_radix(&paire, 16).unwrap_or(0));
        i += 2;
    }
    String::from_utf8_lossy(&octets).to_string()
}

pub fn moodit_id() -> String {
    // Identifiant IMPRÉVISIBLE par appel, tiré de /dev/urandom : sans lui, le code noté — dont
    // le stdout EST le canal de réponse — pouvait imprimer la réponse attendue avant la question.
    let mut brut = [0u8; 8];
    use std::io::Read;
    std::fs::File::open("/dev/urandom").unwrap().read_exact(&mut brut).unwrap();
    brut.iter().map(|o| format!("{:02x}", o)).collect()
}

// Canal des requêtes du NOTEUR : une COPIE du descripteur 1, prise par moodit_demarre avant le
// harnais, dont le descripteur 1 pointe ensuite vers /dev/null — un println! de débogage du prof
// (« ATTENDU 42 ») partait sinon dans le tube du processus étudiant, qui pouvait le lire.
static MOODIT_CANAL: std::sync::OnceLock<std::sync::Mutex<std::fs::File>> = std::sync::OnceLock::new();

extern "C" {
    fn dup(fd: i32) -> i32;
    fn dup2(de: i32, vers: i32) -> i32;
    fn open(chemin: *const u8, drapeaux: i32, ...) -> i32;
    fn close(fd: i32) -> i32;
}

pub fn moodit_demarre() {
    use std::os::unix::io::FromRawFd;
    unsafe {
        let copie = dup(1);
        if copie < 0 {
            return;
        }
        let _ = MOODIT_CANAL.set(std::sync::Mutex::new(std::fs::File::from_raw_fd(copie)));
        let nul = open(b"/dev/null\\0".as_ptr(), 1);
        if nul >= 0 {
            dup2(nul, 1);
            close(nul);
        }
    }
}

pub fn moodit_appel(id: &str, requete: &str) -> String {
    // Saut de ligne AVANT la requête : un print! du harnais sans fin de ligne s'y collait.
    match MOODIT_CANAL.get() {
        Some(canal) => {
            let mut canal = canal.lock().unwrap();
            canal.write_all(format!("\\n{}\\n", requete).as_bytes()).unwrap();
            canal.flush().unwrap();
        }
        None => {
            print!("\\n{}\\n", requete);
            std::io::stdout().flush().unwrap();
        }
    }
    let entree = std::io::stdin();
    for ligne in entree.lock().lines() {
        let ligne = match ligne { Ok(l) => l, Err(_) => break };
        let mut parts = ligne.splitn(3, '|');
        let recu = parts.next().unwrap_or("");
        let etat = parts.next().unwrap_or("");
        let valeur = parts.next().unwrap_or("");
        // Seule une réponse portant l'identifiant DE CET APPEL compte.
        if recu != id { continue; }
        if etat != "ok" {
            eprintln!("[MOODIT] appel refuse par le code soumis");
            std::process::exit(3);
        }
        return valeur.to_string();
    }
    eprintln!("[MOODIT] processus etudiant termine");
    std::process::exit(3);
}

}

#[allow(unused_imports)]
use moodit_rt::{moodit_appel, moodit_dehexe, moodit_hexe, moodit_id};
#[allow(unused_imports)]
use ::std::io::Write as MooditWrite;

%s

%s

fn moodit_harnais() -> bool {
%s
}

fn main() {
    // Panique du HARNAIS (le code du prof, `assert_eq!` compris) : relayée `[MOODIT] harnais: `
    // comme en Java, Go et C#, et non par le message par défaut de Rust, que rpc_verdict ne
    // reconnaissait pas (il désignait alors l'étudiant). Sans saut de ligne : le texte peut
    // venir du code soumis, et une ligne fabriquée est la matière première d'une forge.
    ::std::panic::set_hook(::std::boxed::Box::new(|moodit_info| {
        let moodit_charge = moodit_info.payload();
        let mut moodit_msg: ::std::string::String = match moodit_charge.downcast_ref::<&str>() {
            Some(moodit_s) => (*moodit_s).to_string(),
            None => match moodit_charge.downcast_ref::<::std::string::String>() {
                Some(moodit_s) => moodit_s.clone(),
                None => ::std::string::String::from("panique"),
            },
        };
        // BORNE (GRADER_RELAY_CAP) : le message d'un `assert_eq!` cite la valeur rendue par le
        // code soumis ; sans borne, une chaîne de 33 Mio poussait grader.err au plafond et le
        // cas accusait le HARNAIS d'écrire trop (note_grader_output_lost). Coupe sur une
        // frontière de caractère : `truncate` panique sinon.
        if moodit_msg.len() > 4096 {
            let mut moodit_fin = 4096;
            while !moodit_msg.is_char_boundary(moodit_fin) {
                moodit_fin -= 1;
            }
            moodit_msg.truncate(moodit_fin);
            moodit_msg.push_str("...(message tronque)");
        }
        // Écriture SANS panique (cf. plus bas) : une panique dans le crochet avorte le noteur.
        let _ = writeln!(::std::io::stderr(), "[MOODIT] harnais: {}",
                         moodit_msg.replace('\\n', " ").replace('\\r', " "));
    }));
    moodit_rt::moodit_demarre();
    let ok = ::std::panic::catch_unwind(moodit_harnais).unwrap_or(false);
    if ok {
        // Le nonce est écrit SANS paniquer : son stderr est `grader.err`, un fichier du tmpfs
        // du noteur, et sur un tmpfs plein la macro d'écriture sur stderr panique — sortie
        // 101, jamais 0, donc grader_output_lost ne voyait pas la sortie perdue et le cas
        // sortait « Le harnais a renvoyé faux ». Ici l'échec d'écriture est ignoré et le
        // noteur sort en 0 : le superviseur en fait un cas interrompu (panne de plateforme).
        let mut moodit_err = ::std::io::stderr();
        let _ = writeln!(moodit_err);
        let _ = writeln!(moodit_err, "%s");
        let _ = moodit_err.flush();
        ::std::process::exit(0);
    }
    ::std::process::exit(1);
}
''' % ("\n\n".join(stubs), rust_object_stub(obj_list, field_list),
       harness_verbatim(harness_code),
       nonce)


def rust_server_source(methods, student_source, obj_list=(), field_list=None):
    """Programme ÉTUDIANT Rust : son code + aiguillage typé (fonctions et objets). PURE (testée)."""
    stacks, object_branches = rust_object_dispatch(obj_list, field_list)
    branches = []
    for ret, ident, types in methods:
        # MÊME table que les bouchons et l'aiguillage des objets (RUST_CONV) : une copie à part
        # est restée en arrière à chaque changement d'invariant, et c'est ainsi que l'encodage
        # des chaînes a été oublié une première fois.
        reads = ['            let a%d = %s;' % (i, RUST_CONV[t] % 'args.next().unwrap_or("")')
                    for i, t in enumerate(types)]
        # `crate::` : le serveur déclare ses propres locales (`id`, `args`, `premier`, `cle`,
        # `a0`…), et en Rust une locale masque une fonction du même nom. Une `fn premier` ou une
        # `fn id` soumise ne compilait plus — « Échec de compilation » sur une réponse juste.
        # Le chemin absolu désigne la fonction du code soumis quelles que soient les locales.
        call_expr = "crate::%s(%s)" % (ident, ", ".join("a%d" % i for i in range(len(types))))
        if ret == "String":
            call_expr = "moodit_hexe(&%s)" % call_expr
        branches.append('        "%s" => {\n%s\n            format!("{}|ok|{}", id, %s)\n        }'
                   % (ident, "\n".join(reads), call_expr))
    return '''%s

// MODULE A PART : un module enfant ne voit AUCUN nom du module parent sans le nommer. Le serveur
// partageait la portee du code soumis, et tout nom soumis pouvait y prendre la place d'un des
// siens : une `const id` ou un `static args` (un motif `let id = …` les designe alors, et ne
// lie plus rien), un `type Result<T> = …` (idiome courant), une `struct Vec`. Ici, le code
// soumis n'est atteint que par un chemin `crate::` explicite.
mod moodit_srv {

// ALIASES : le serveur partage le fichier du code soumis, et un `use std::io::Write;` chez
// l'etudiant (banal pour un flush) levait E0252, nom defini deux fois. Les methodes de trait
// marchent des que le trait est en portee, quel que soit son nom.
use std::io::{BufRead as MooditBufRead, Write as MooditWrite};
%s

fn moodit_hexe(s: &str) -> String {
    // Chaine → HEXADECIMAL : le fil est a champs separes par « | », une ligne par message.
    let mut sortie = String::from("H");
    for octet in s.as_bytes() {
        sortie.push_str(&format!("{:02x}", octet));
    }
    sortie
}

fn moodit_dehexe(v: &str) -> String {
    let v = v.trim();
    if !v.starts_with('H') {
        return v.to_string();
    }
    let mut octets = Vec::new();
    let chiffres: Vec<char> = v.chars().skip(1).collect();
    let mut i = 0;
    while i + 1 < chiffres.len() {
        let paire: String = chiffres[i..i + 2].iter().collect();
        octets.push(u8::from_str_radix(&paire, 16).unwrap_or(0));
        i += 2;
    }
    String::from_utf8_lossy(&octets).to_string()
}

pub fn moodit_serve() {
%s
    let entree = std::io::stdin();
    for ligne in entree.lock().lines() {
        let ligne = match ligne { Ok(l) => l, Err(_) => break };
        let mut args = ligne.split('|');
        let id = args.next().unwrap_or("").to_string();
        let premier = args.next().unwrap_or("").to_string();
        // Protocole : id|op|nom|poignée|args… pour `new`/`method`, id|call|fonction|args…
        // pour une fonction libre. L'op « call » explicite (comme en C) : sans lui, une
        // fonction libre nommée `new` ou `method` était prise pour une opération objet.
        let cle = if premier == "new" || premier == "method" {
            format!("{}|{}", premier, args.next().unwrap_or(""))
        } else if premier == "call" {
            args.next().unwrap_or("").to_string()
        } else {
            String::new()
        };
        let reponse = match cle.as_str() {
%s
%s
            _ => format!("{}|err|fonction inconnue", id),
        };
        print!("\\n{}\\n", reponse);
        std::io::stdout().flush().unwrap();
    }
}

}

fn main() {
    moodit_srv::moodit_serve();
}
''' % (rust_without_main(student_source),
       "".join("#[allow(unused_imports)]\nuse crate::%s as _;\n" % t
               for t in rust_implemented_traits(student_source)),
       stacks, "\n".join(branches), object_branches)


# `main` nu ou précédé de modificateurs : `pub fn main()` n'était pas renommé, le `fn main()`
# du serveur le doublait (E0428), et une réponse juste était notée 0 avec une erreur qui désigne
# du code généré. Même ancre que RUST_FN — début de ligne OU après `{`, `}`, `;` — et attributs
# admis devant : `fn f() -> i32 { 2 } fn main() {}` sur une ligne et `#[allow(dead_code)] fn
# main() {}` gardaient leur `main`, avec le même doublon. Qualificatifs bornés à trois (il n'en
# existe que trois) : leur `\s+` franchit les fins de ligne, et répétés sans borne ils rendaient
# le motif quadratique sur une source faite de `const` un par ligne. Même raison pour les
# attributs et la restriction de visibilité, bornés en longueur et en nombre : `;#[` répété
# sur une seule ligne relisait la ligne entière depuis chaque `;` (12 s par cas pour 100 Ko).
RUST_MAIN = re.compile(
    r"((?:^|(?<=[{};]))[ \t]*(?:#\[[^\]\n]{0,200}\][ \t]*){0,8}"
    r"(?:pub(?:\s*\([^()\n]{0,80}\))?\s+)?(?:(?:const|async|unsafe)\s+){0,3})fn\s+main\s*\(\s*\)",
    re.M)


def rust_without_main(source):
    """Code étudiant dont le `main` de PREMIER NIVEAU est renommé : le serveur fournit le point
    d'entrée. PURE (testée). Les modificateurs sont conservés.

    Seul le `main` de profondeur 0 double celui du serveur. Celui d'un sous-module, d'un `impl`
    ou d'un trait est un nom que le code soumis appelle (`outils::main()`, `A::main()`, `main()`
    depuis le module) : le renommer sans réécrire ses appels cassait la compilation d'une
    réponse juste. La profondeur vient de code_depths, comme pour rust_signatures."""
    text = source or ""
    depths = _closings(text)[0]  # mémoïsé : une passe par texte, pas une par fonction
    # Repéré sur le texte BLANCHI (mêmes positions) : un `fn main() {}` dans une chaîne de
    # premier niveau (`r#"…"#`) était réécrit, et une fonction qui rend ce texte changeait.
    blanked = blank_code(text, rust=True)
    if len(blanked) != len(text):
        blanked = text
    out, last = [], 0
    for hit in RUST_MAIN.finditer(blanked):
        if depths[hit.end(1)] != 0:
            continue
        out.append(text[last:hit.end(1)] + "fn __moodit_student_main()")
        last = hit.end(0)
    return "".join(out) + text[last:]


# ─────────────────── C# : bouchon et aiguillage TYPÉS, protocole texte ───────────────────
# mono autorise l'appel natif (dup2) et la réflexion : c'est précisément pourquoi le noteur doit
# vivre AILLEURS. Ici il n'y a plus rien à détourner dans le processus de l'étudiant.
# Bouchons lus sur l'assemblage COMPILÉ du code soumis (#116) : le serveur étudiant décrit, par
# réflexion sur les seules métadonnées (`mono etu.exe --api`), ses types, leur hiérarchie, leurs
# génériques, membres et interfaces ; chaque membre y est désigné par son JETON de métadonnées,
# que le bouchon renvoie tel quel. Plus de lecture du texte par expressions régulières, plus de
# résolution par nom ni d'une seule classe par question : la POO entière est relayée.
CS_RT = "global::MooditRt.MooditRpc"
# Profondeur au plus d'une référence de type (arguments génériques imbriqués) et d'une chaîne
# de types imbriqués : au-delà, non transportable (rien d'un exercice n'en approche).
CS_MAX_DEPTH = 32
CS_NAME = re.compile(r"[^\W\d]\w*\Z")
CS_PRIMS = ("int", "long", "double", "bool", "string", "char", "float", "short", "byte", "sbyte",
            "ushort", "uint", "ulong", "decimal")
# Interfaces du framework gardées : nom C#, membres [(retour, nom, [paramètres])] où `!0` est
# l'argument de type de l'interface.
CS_KEPT = {
    ("IComparable", 0): ("global::System.IComparable", [("int", "CompareTo", ["object"])]),
    ("IComparable", 1): ("global::System.IComparable", [("int", "CompareTo", [("g", 0)])]),
    ("IEquatable", 1): ("global::System.IEquatable", [("bool", "Equals", [("g", 0)])]),
    ("IDisposable", 0): ("global::System.IDisposable", [("void", "Dispose", [])]),
    ("ICloneable", 0): ("global::System.ICloneable", [("object", "Clone", [])]),
    ("IComparer", 0): ("global::System.Collections.IComparer", [("int", "Compare", ["object", "object"])]),
    ("IComparer", 1): ("global::System.Collections.Generic.IComparer",
                       [("int", "Compare", [("g", 0), ("g", 0)])]),
    ("IEqualityComparer", 1): ("global::System.Collections.Generic.IEqualityComparer",
                               [("bool", "Equals", [("g", 0), ("g", 0)]), ("int", "GetHashCode", [("g", 0)])]),
}
CS_OPERATORS = {
    "op_Addition": "+", "op_Subtraction": "-", "op_Multiply": "*", "op_Division": "/",
    "op_Modulus": "%", "op_Equality": "==", "op_Inequality": "!=", "op_LessThan": "<",
    "op_GreaterThan": ">", "op_LessThanOrEqual": "<=", "op_GreaterThanOrEqual": ">=",
    "op_UnaryNegation": "-", "op_UnaryPlus": "+", "op_LogicalNot": "!", "op_OnesComplement": "~",
    "op_Increment": "++", "op_Decrement": "--", "op_BitwiseAnd": "&", "op_BitwiseOr": "|",
    "op_ExclusiveOr": "^", "op_LeftShift": "<<", "op_RightShift": ">>", "op_True": "true",
    "op_False": "false", "op_Implicit": "implicit", "op_Explicit": "explicit",
}
CS_OBJECT_MEMBERS = frozenset(("Equals", "GetHashCode", "ToString", "Finalize"))


def cs_parse_ref(text):
    """Référence de type de l'inventaire → arbre, ou None (`x`, illisible). PURE (testée).

    `int`… `object` `void` → la chaîne ; `!n` → ("g", n) ; `!!n` → ("mg", n) ; `?R` → ("n", R) ;
    `@jeton[R,…]` → ("t", jeton, [R…]) ; `#Nom[R,…]` → ("i", nom, [R…])."""
    pos = [0]

    def one(depth=0):
        s, i = text, pos[0]
        # Profondeur BORNÉE (CS_MAX_DEPTH) : au-delà, le type n'est pas transportable — un
        # générique imbriqué mille fois aurait épuisé la pile de Python.
        if i >= len(s) or depth > CS_MAX_DEPTH:
            raise ValueError
        if s.startswith("!!", i) or s.startswith("!", i):
            kind = "mg" if s.startswith("!!", i) else "g"
            i += 2 if kind == "mg" else 1
            m = re.compile(r"\d{1,4}").match(s, i)
            if not m:
                raise ValueError
            pos[0] = m.end()
            return (kind, int(m.group()))
        if s[i] == "?":
            pos[0] = i + 1
            inner = one(depth + 1)
            return ("n", inner)
        m = re.compile(r"(@\d{1,10}|#[A-Za-z]{1,32}|[a-z]{2,8})").match(s, i)
        if not m:
            raise ValueError
        head, pos[0] = m.group(), m.end()
        args = []
        if pos[0] < len(s) and s[pos[0]] == "[":
            pos[0] += 1
            while True:
                args.append(one(depth + 1))
                if pos[0] < len(s) and s[pos[0]] == ",":
                    pos[0] += 1
                    continue
                if pos[0] < len(s) and s[pos[0]] == "]":
                    pos[0] += 1
                    break
                raise ValueError
        if head.startswith("@"):
            return ("t", int(head[1:]), args)
        if head.startswith("#"):
            if (head[1:], len(args)) not in CS_KEPT:
                raise ValueError
            return ("i", head[1:], args)
        if args or head not in CS_PRIMS + ("object", "void"):
            raise ValueError
        return head

    try:
        tree = one()
    except (ValueError, IndexError):
        return None
    return tree if pos[0] == len(text) else None


def cs_ref_uses(ref):
    """Jetons de types soumis cités par une référence. PURE."""
    if isinstance(ref, str):
        return set()
    if ref[0] == "t":
        found = {ref[1]}
        for a in ref[2]:
            found |= cs_ref_uses(a)
        return found
    if ref[0] == "i":
        found = set()
        for a in ref[2]:
            found |= cs_ref_uses(a)
        return found
    if ref[0] == "n":
        return cs_ref_uses(ref[1])
    return set()


def cs_subst(ref, args):
    """`!n` remplacé par args[n] (membre d'une interface vu de la classe qui l'implémente). PURE."""
    if isinstance(ref, str):
        return ref
    if ref[0] == "g":
        return args[ref[1]] if ref[1] < len(args) else None
    if ref[0] == "n":
        inner = cs_subst(ref[1], args)
        return None if inner is None else ("n", inner)
    if ref[0] in ("t", "i"):
        out = [cs_subst(a, args) for a in ref[2]]
        return None if None in out else (ref[0], ref[1], out)
    return ref


def cs_gparams(text):
    """`T:+ U:cn` → [(nom, drapeaux)], ou None si un nom est invalide. PURE."""
    out = []
    for piece in (text or "").split():
        name, _, flags = piece.partition(":")
        if not CS_NAME.match(name) or not re.fullmatch(r"[+\-csn]*", flags):
            return None
        out.append((name, flags))
    return out


def cs_params(text):
    """Paramètres `R R= …` → [(arbre, optionnel)], ou None si l'un n'est pas transportable."""
    out = []
    for piece in (text or "").split():
        optional = piece.endswith("=")
        ref = cs_parse_ref(piece[:-1] if optional else piece)
        if ref is None or ref == "void":
            return None
        out.append((ref, optional))
    return out


def cs_usable_name(name):
    """Nom soumis utilisable dans un bouchon : identifiant, hors de l'espace `Moodit*`. PURE."""
    return bool(CS_NAME.match(name or "")) and not name.startswith(("Moodit", "__moodit"))


def cs_api_model(dump):
    """Inventaire `--api` du serveur C# → modèle {jeton: type}. PURE (testée).

    L'inventaire est écrit par le processus du code soumis : chaque champ est validé (nom
    d'identifiant, jeton entier, référence de type lisible), une ligne invalide est ignorée."""
    types, members, verdict_depth = {}, [], {}
    for line in (dump or "").split("\n"):
        f = line.split("\t")
        try:
            if f[0] == "T" and len(f) in (11, 12):
                tid = int(f[1])
                gps = cs_gparams(f[7])
                if gps is None or f[2] not in ("class", "struct", "interface", "enum"):
                    continue
                ns = f[4]
                if ns and not all(CS_NAME.match(p) for p in ns.split(".")):
                    continue
                types[tid] = {
                    "id": tid, "kind": f[2], "abstract": "a" in f[3], "sealed": "s" in f[3],
                    "flags_enum": "f" in f[3], "ns": ns, "name": f[5],
                    "outer": None if f[6] == "-" else int(f[6]), "gparams": gps,
                    "base": None if f[8] == "-" else cs_parse_ref(f[8]),
                    "ifaces": [r for r in (cs_parse_ref(p) for p in f[9].split()) if r is not None],
                    "underlying": None if f[10] == "-" else cs_parse_ref(f[10]),
                    # Classe d'EXCEPTION : sa première base de la bibliothèque (System.…).
                    "exception": f[11] if len(f) == 12 and f[2] == "class"
                    and re.fullmatch(r"System(\.[A-Za-z]{1,64}){1,4}", f[11]) else None,
                    "ctors": [], "methods": [], "props": [], "fields": [], "literals": []}
            elif f[0] in ("E", "C", "M", "P", "F"):
                members.append(f)
        except ValueError:
            continue
    for f in members:
        try:
            owner = types.get(int(f[1]))
        except ValueError:
            continue
        if owner is None:
            continue
        try:
            if f[0] == "E" and len(f) == 4 and cs_usable_name(f[2]) and re.fullmatch(r"-?\d{1,20}", f[3]):
                owner["literals"].append((f[2], f[3]))
            elif f[0] == "C" and len(f) == 4:
                params = cs_params(f[3])
                if params is not None:
                    owner["ctors"].append({"tok": int(f[2]), "params": params})
            elif f[0] == "M" and len(f) == 9:
                gps, ret, params = cs_gparams(f[5]), cs_parse_ref(f[6]), cs_params(f[7])
                if gps is None or ret is None or params is None or not cs_usable_name(f[4]):
                    continue
                owner["methods"].append({
                    "tok": int(f[2]), "static": "s" in f[3], "private": "p" in f[3],
                    "operator": "O" in f[3], "extension": "x" in f[3], "name": f[4],
                    "gparams": gps, "ret": ret, "params": params, "override": f[8]})
            elif f[0] == "P" and len(f) == 9:
                ref, params = cs_parse_ref(f[4]), cs_params(f[7])
                if ref is None or ref == "void" or params is None or not cs_usable_name(f[2]):
                    continue
                owner["props"].append({
                    "name": f[2], "static": "s" in f[3], "type": ref,
                    "get": None if f[5] == "-" else int(f[5]), "set": None if f[6] == "-" else int(f[6]),
                    "params": params, "override": f[8]})
            elif f[0] == "F" and len(f) == 6:
                ref = cs_parse_ref(f[5])
                if ref is None or ref == "void" or not cs_usable_name(f[4]):
                    continue
                owner["fields"].append({"tok": int(f[2]), "static": "s" in f[3],
                                        "readonly": "r" in f[3], "name": f[4], "type": ref})
        except ValueError:
            continue
    # Types UTILISABLES : nom valide, englobant utilisable (pas une interface), chaîne
    # d'englobants finie et d'au plus CS_MAX_DEPTH niveaux. Chaque chaîne est parcourue UNE
    # fois (verdicts mémoïsés) : un point fixe la relisait une fois par niveau, quadratique.
    verdict = {}
    for tid in types:
        chain, seen, cur = [], set(), tid
        while cur is not None and cur not in verdict and cur in types and cur not in seen:
            chain.append(cur)
            seen.add(cur)
            cur = types[cur]["outer"]
        ok = cur is None or verdict.get(cur, False)
        depth = 0 if cur is None or not ok else verdict_depth.get(cur, 0)
        for node in reversed(chain):
            t = types[node]
            parent = types.get(t["outer"]) if t["outer"] is not None else None
            depth = depth + 1 if parent is not None else 0
            ok = (ok and cs_usable_name(t["name"]) and depth <= CS_MAX_DEPTH
                  and (parent is None or parent["kind"] != "interface"))
            verdict[node] = ok
            verdict_depth[node] = depth
    model = {tid: t for tid, t in types.items() if verdict.get(tid)}
    for t in model.values():
        outer = model.get(t["outer"]) if t["outer"] is not None else None
        t["own_from"] = len(outer["gparams"]) if outer else 0
    return model


def cs_ok(ref, model):
    """La référence ne cite que des types du modèle. PURE."""
    return ref is not None and all(tid in model for tid in cs_ref_uses(ref))


class CsCtx:
    """Noms des paramètres de type en portée (type englobant, méthode)."""

    def __init__(self, model, tnames=(), mnames=()):
        self.model, self.tnames, self.mnames = model, list(tnames), list(mnames)

    def with_method(self, mnames):
        return CsCtx(self.model, self.tnames, mnames)


def cs_type_path(tid, args, ctx):
    """Nom C# complet du type soumis `tid` avec ses arguments (tous niveaux confondus)."""
    t = ctx.model[tid]
    own = args[t["own_from"]:]
    tail = "@" + t["name"] + ("<" + ", ".join(cs_render(a, ctx) for a in own) + ">" if own else "")
    if t["outer"] is not None:
        return cs_type_path(t["outer"], args[:t["own_from"]], ctx) + "." + tail
    return "global::" + "".join("@" + p + "." for p in t["ns"].split(".") if p) + tail


def cs_render(ref, ctx):
    """Arbre de type → syntaxe C#. PURE."""
    if isinstance(ref, str):
        return ref
    if ref[0] == "g":
        return "@" + ctx.tnames[ref[1]]
    if ref[0] == "mg":
        return "@" + ctx.mnames[ref[1]]
    if ref[0] == "n":
        return "global::System.Nullable<" + cs_render(ref[1], ctx) + ">"
    if ref[0] == "i":
        name = CS_KEPT[(ref[1], len(ref[2]))][0]
        return name + ("<" + ", ".join(cs_render(a, ctx) for a in ref[2]) + ">" if ref[2] else "")
    return cs_type_path(ref[1], ref[2], ctx)


def cs_tok_expr(ref, ctx):
    """Expression C# (chaîne) du jeton de fil d'un type, paramètres de type résolus à
    l'exécution par `Tok(typeof(T))`. PURE."""
    parts = []

    def walk(r):
        if isinstance(r, str):
            parts.append(("lit", r))
        elif r[0] in ("g", "mg"):
            name = ctx.tnames[r[1]] if r[0] == "g" else ctx.mnames[r[1]]
            parts.append(("expr", CS_RT + ".Tok(typeof(@" + name + "))"))
        elif r[0] == "n":
            parts.append(("lit", "?"))
            walk(r[1])
        else:
            parts.append(("lit", ("@" + str(r[1])) if r[0] == "t" else "#" + r[1]))
            if r[2]:
                parts.append(("lit", "["))
                for k, a in enumerate(r[2]):
                    if k:
                        parts.append(("lit", ","))
                    walk(a)
                parts.append(("lit", "]"))

    walk(ref)
    out, buf = [], ""
    for kind, text in parts:
        if kind == "lit":
            buf += text
        else:
            if buf:
                out.append('"' + buf + '"')
                buf = ""
            out.append(text)
    if buf:
        out.append('"' + buf + '"')
    return "(" + " + ".join(out) + ")"


def cs_self_ref(t):
    """Référence du type `t` à lui-même, ses paramètres de type en arguments. PURE."""
    return ("t", t["id"], [("g", k) for k in range(len(t["gparams"]))])


def cs_arities(params):
    """Arités d'appel : toutes, puis sans chacun des paramètres optionnels de fin. PURE."""
    out = [len(params)]
    n = len(params)
    while n > 0 and params[n - 1][1]:
        n -= 1
        out.append(n)
    return out


def cs_exact_first(members):
    """(membre, arité) : toutes les arités EXACTES, puis les arités réduites par les paramètres
    optionnels. FONCTION PURE (testée). À arité égale, la vraie surcharge l'emporte sur celle qui
    omet un paramètre optionnel, comme pour le compilateur."""
    return ([(m, len(m["params"])) for m in members]
            + [(m, n) for m in members for n in cs_arities(m["params"])[1:]])


def cs_constraints(gps):
    """Contraintes SPÉCIALES (class, struct, new()) d'un générique, les seules toujours
    exprimables dans un bouchon : une contrainte de type (`where T : IComparable<T>`) est
    laissée au code soumis, qui la vérifie à l'appel. PURE."""
    clauses = []
    for name, flags in gps:
        cons = []
        if "c" in flags:
            cons.append("class")
        if "s" in flags:
            cons.append("struct")
        if "n" in flags:
            cons.append("new()")
        if cons:
            clauses.append(" where @%s : %s" % (name, ", ".join(cons)))
    return "".join(clauses)


def cs_gdecl(gps, variance=False):
    """Liste `<@T, @U>` des paramètres de type (variance `in`/`out` pour une interface). PURE."""
    if not gps:
        return ""
    return "<" + ", ".join((("out " if "+" in f else "in " if "-" in f else "") if variance else "")
                           + "@" + n for n, f in gps) + ">"


def cs_relay_body(call, ret, ctx, value_self):
    """Corps d'un relais : `call` rend l'objet de la réponse ; état de `this` mis à jour pour un
    bouchon de structure."""
    lines = ["string e;"]
    if ret == "void":
        lines.append(call + ";")
    else:
        lines.append("object r = " + call + ";")
    if value_self:
        lines.append("if (e != null) { __mooditS = e; }")
    if ret != "void":
        lines.append("return %s.R<%s>(r);" % (CS_RT, cs_render(ret, ctx)))
    return " ".join(lines)


def cs_stub_source(model, main=None):
    """Bouchons C# de tout le code soumis, à leur place (espaces de noms, imbrication), avec
    hiérarchie, interfaces, génériques, opérateurs, propriétés et champs. PURE (testée).

    `main` : type de la classe PRINCIPALE (cs_main_type), qui reçoit EN PLUS les méthodes
    statiques des autres classes non génériques, relayées à leur classe — comme en Java : le
    harnais `Solution.Doubler(5)` est noté quand l'étudiant a mis la fonction dans une classe à
    côté."""
    children = {}
    for tid, t in model.items():
        children.setdefault(t["outer"], []).append(tid)
    impls = []

    def soi(t, ctx):
        if t["kind"] == "struct":
            return "%s.SoiV(%s, __mooditS)" % (CS_RT, cs_tok_expr(cs_self_ref(t), ctx))
        return '"o" + MooditH'

    def members(t, ctx, ind):
        out = []
        value = t["kind"] == "struct"
        ty = cs_tok_expr(cs_self_ref(t), ctx)
        self_expr = soi(t, ctx)
        seen = set()
        if t["kind"] in ("class", "struct") and not (t["kind"] == "class" and t["abstract"]):
            # Arités EXACTES d'abord : `F(int a, int b = 10)` déclarée avant `F(int a)` ne prend
            # pas l'arité 1 à la vraie surcharge (le bouchon `F(5)` relayait la première).
            for c, n in cs_exact_first(t["ctors"]):
                if not all(cs_ok(p, model) for p, _ in c["params"]):
                    continue
                ps = c["params"][:n]
                key = ("ctor", tuple(cs_render(p, ctx) for p, _ in ps))
                if key in seen or (value and n == 0):
                    continue
                seen.add(key)
                decl = ", ".join("%s a%d" % (cs_render(p, ctx), k) for k, (p, _) in enumerate(ps))
                args = "new object[] { %s }" % ", ".join("a%d" % k for k in range(n))
                if value:
                    out.append('%spublic @%s(%s) { __mooditS = %s.NouvelleValeur(%s, "%d", %s); }'
                               % (ind, t["name"], decl, CS_RT, ty, c["tok"], args))
                else:
                    out.append('%spublic @%s(%s) : this(%s.Nouvelle(%s, "%d", %s)) { }'
                               % (ind, t["name"], decl, CS_RT, ty, c["tok"], args))
        for m, n in cs_exact_first(t["methods"]):
            if m["override"] == "@" or (m["override"] == "B" and m["name"] in CS_OBJECT_MEMBERS):
                continue
            if m["name"] == "Finalize" or (m["name"] == "Main" and m["static"]):
                continue
            if not cs_ok(m["ret"], model) or not all(cs_ok(p, model) for p, _ in m["params"]):
                continue
            if t["kind"] == "interface" and m["static"]:
                continue
            mctx = ctx.with_method([g for g, _ in m["gparams"]])
            ps = m["params"][:n]
            rendered = tuple(cs_render(p, mctx) for p, _ in ps)
            key = ("m", m["name"], len(m["gparams"]), rendered,
                   cs_render(m["ret"], mctx) if m["operator"] else "")
            if key in seen:
                continue
            seen.add(key)
            decl = ", ".join("%s a%d" % (r, k) for k, r in enumerate(rendered))
            ret = cs_render(m["ret"], mctx)
            if t["kind"] == "interface":
                out.append("%s%s @%s%s(%s)%s;" % (ind, ret, m["name"], cs_gdecl(m["gparams"]), decl,
                                                  cs_constraints(m["gparams"])))
                continue
            if m["extension"] and n:
                decl = "this " + decl
            args = "new object[] { %s }" % ", ".join("a%d" % k for k in range(n))
            mg = ("%s.Mg(%s)" % (CS_RT, ", ".join("typeof(@%s)" % g for g, _ in m["gparams"]))
                  if m["gparams"] else "null")
            target = '"-"' if m["static"] else self_expr
            call = '%s.Appel(%s, "%d", %s, %s, %s, out e)' % (CS_RT, ty, m["tok"], mg, target, args)
            body = cs_relay_body(call, m["ret"], mctx, value and not m["static"])
            if m["operator"]:
                sym = CS_OPERATORS.get(m["name"])
                if sym is None:
                    continue
                if sym in ("implicit", "explicit"):
                    out.append("%spublic static %s operator %s(%s) { %s }" % (ind, sym, ret, decl, body))
                else:
                    out.append("%spublic static %s operator %s(%s) { %s }" % (ind, ret, sym, decl, body))
                continue
            mods = "public static " if m["static"] else "public "
            out.append("%s%s%s @%s%s(%s)%s { %s }" % (
                ind, mods, ret, m["name"], cs_gdecl(m["gparams"]), decl,
                cs_constraints(m["gparams"]), body))
        if t["id"] == main:
            # Noms déjà portés par la classe principale (champs, propriétés, types imbriqués, la
            # classe elle-même) : une méthode copiée du même nom ne compilait pas (CS0102, CS0542).
            taken = ({t["name"]} | {p["name"] for p in t["props"]} | {f["name"] for f in t["fields"]}
                     | {model[c]["name"] for c in children.get(t["id"], ())})
            for other in model.values():
                if other["id"] == main or other["kind"] not in ("class", "struct") or other["gparams"]:
                    continue
                oty = cs_tok_expr(cs_self_ref(other), ctx)
                for m, n in cs_exact_first(other["methods"]):
                    if (not m["static"] or m["operator"] or m["extension"] or m["gparams"]
                            or m["name"] == "Main" or m["name"] in taken or not cs_ok(m["ret"], model)
                            or not all(cs_ok(q, model) for q, _ in m["params"])):
                        continue
                    ps = m["params"][:n]
                    rendered = tuple(cs_render(q, ctx) for q, _ in ps)
                    key = ("m", m["name"], 0, rendered, "")
                    if key in seen:
                        continue
                    seen.add(key)
                    decl = ", ".join("%s a%d" % (r, k) for k, r in enumerate(rendered))
                    args = "new object[] { %s }" % ", ".join("a%d" % k for k in range(n))
                    call = '%s.Appel(%s, "%d", null, "-", %s, out e)' % (CS_RT, oty, m["tok"], args)
                    out.append("%spublic static %s @%s(%s) { %s }" % (
                        ind, cs_render(m["ret"], ctx), m["name"], decl,
                        cs_relay_body(call, m["ret"], ctx, False)))
        for p in t["props"]:
            if p["override"] == "@" or not cs_ok(p["type"], model):
                continue
            # Redéfinition d'une propriété d'Exception (`Message`…) : le bouchon d'exception la
            # relaie déjà (op `msg`), une seconde déclaration ne compilerait pas.
            if p["override"] == "B" and t.get("exception"):
                continue
            if not all(cs_ok(q, model) for q, _ in p["params"]):
                continue
            if t["kind"] == "interface" and p["static"]:
                continue
            key = ("p", p["name"] if not p["params"] else "this",
                   tuple(cs_render(q, ctx) for q, _ in p["params"]))
            if key in seen:
                continue
            seen.add(key)
            typ = cs_render(p["type"], ctx)
            idx = [cs_render(q, ctx) for q, _ in p["params"]]
            head = ("this[%s]" % ", ".join("%s a%d" % (r, k) for k, r in enumerate(idx))
                    if idx else "@" + p["name"])
            if t["kind"] == "interface":
                acc = (" get;" if p["get"] is not None else "") + (" set;" if p["set"] is not None else "")
                out.append("%s%s %s {%s }" % (ind, typ, head, acc))
                continue
            target = '"-"' if p["static"] else self_expr
            value_self = value and not p["static"]
            parts = []
            if p["get"] is not None:
                call = '%s.Appel(%s, "%d", null, %s, new object[] { %s }, out e)' % (
                    CS_RT, ty, p["get"], target, ", ".join("a%d" % k for k in range(len(idx))))
                parts.append("get { %s }" % cs_relay_body(call, p["type"], ctx, value_self))
            if p["set"] is not None:
                call = '%s.Appel(%s, "%d", null, %s, new object[] { %s }, out e)' % (
                    CS_RT, ty, p["set"], target,
                    ", ".join(["a%d" % k for k in range(len(idx))] + ["value"]))
                parts.append("set { %s }" % cs_relay_body(call, "void", ctx, value_self))
            out.append("%spublic %s%s %s { %s }" % (ind, "static " if p["static"] else "", typ, head,
                                                    " ".join(parts)))
        if t["kind"] in ("class", "struct"):
            for fd in t["fields"]:
                if not cs_ok(fd["type"], model):
                    continue
                key = ("p", fd["name"], ())
                if key in seen:
                    continue
                seen.add(key)
                typ = cs_render(fd["type"], ctx)
                target = '"-"' if fd["static"] else self_expr
                value_self = value and not fd["static"]
                ft = fd["type"]
                if ((fd["static"] or not value) and not fd["readonly"] and isinstance(ft, tuple)
                        and ft[0] == "t" and model[ft[1]]["kind"] == "struct"):
                    # Champ STRUCTURE modifiable d'une classe (ou statique) : rendu PAR RÉFÉRENCE
                    # à une copie locale, réécrite au serveur avant la requête suivante
                    # (MooditRpc.Attend). En propriété ordinaire, `r.P.Y = 4` ne compilait pas
                    # (CS1612) ; `var p = r.P; p.Y = 4;` copie, et laisse le champ intact, comme
                    # en C#. Un champ d'INSTANCE d'une structure ne le peut pas (`ref` vers un
                    # champ de `this` interdit dans une structure) : propriété ordinaire.
                    c, v, k = "__mooditC%d" % fd["tok"], "__mooditV%d" % fd["tok"], fd["tok"]
                    st = "static " if fd["static"] else ""
                    # Clé : type À L'EXÉCUTION compris — `Box<int>.O` et `Box<long>.O` ont
                    # chacun leur copie, leurs écritures en attente sont distinctes.
                    key_expr = (ty + ' + ":-"') if fd["static"] else target
                    out.append("%sinternal %s%s %s;" % (ind, st, typ, c))
                    out.append("%sinternal %sstring %s;" % (ind, st, v))
                    out.append(
                        '%spublic %sref %s @%s { get { string e; %s = %s.R<%s>(%s.Lire(%s, "%d", %s, out e)); '
                        '%s = %s.EtatDe(%s); %s.Attend(%s + ":%s:%d", () => { string s = %s.EtatDe(%s); '
                        'if (s != %s) { string e2; %s.Ecrire(%s, "%d", %s, %s, out e2); %s = s; } }); '
                        'return ref %s; } }' % (
                            ind, st, typ, fd["name"], c, CS_RT, typ, CS_RT, ty, k, target,
                            v, CS_RT, c, CS_RT, key_expr, t["id"], k, CS_RT, c,
                            v, CS_RT, ty, k, target, c, v, c))
                    continue
                parts = ["get { %s }" % cs_relay_body(
                    '%s.Lire(%s, "%d", %s, out e)' % (CS_RT, ty, fd["tok"], target), fd["type"], ctx,
                    value_self)]
                if not fd["readonly"]:
                    parts.append("set { %s }" % cs_relay_body(
                        '%s.Ecrire(%s, "%d", %s, value, out e)' % (CS_RT, ty, fd["tok"], target),
                        "void", ctx, value_self))
                out.append("%spublic %s%s @%s { %s }" % (ind, "static " if fd["static"] else "", typ,
                                                        fd["name"], " ".join(parts)))
        if t["kind"] in ("class", "struct") and not (t["kind"] == "class" and t["abstract"] and t["sealed"]):
            out.extend(explicit_impls(t["ifaces"], ctx, ind, self_expr, value))
        if value:
            out.append("%spublic override bool Equals(object o) { return %s.R<bool>(%s.Objet(\"eq\", %s, o)); }"
                       % (ind, CS_RT, CS_RT, self_expr))
            out.append("%spublic override int GetHashCode() { return %s.R<int>(%s.Objet(\"hash\", %s, null)); }"
                       % (ind, CS_RT, CS_RT, self_expr))
            out.append("%spublic override string ToString() { return %s.R<string>(%s.Objet(\"str\", %s, null)); }"
                       % (ind, CS_RT, CS_RT, self_expr))
        return out

    def explicit_impls(ifaces, ctx, ind, self_expr, value):
        """Implémentation EXPLICITE de chaque membre de chaque interface : relais au membre de
        l'interface, que le serveur appelle sur l'objet (répartition virtuelle chez l'étudiant)."""
        out = []
        for iref in ifaces:
            if not cs_ok(iref, model):
                continue
            iname = cs_render(iref, ctx)
            ity = cs_tok_expr(iref, ctx)
            if iref[0] == "i":
                for ret, name, ps in CS_KEPT[(iref[1], len(iref[2]))][1]:
                    ret = cs_subst(ret, iref[2]) if not isinstance(ret, str) else ret
                    ps = [p if isinstance(p, str) else cs_subst(p, iref[2]) for p in ps]
                    decl = ", ".join("%s a%d" % (cs_render(p, ctx), k) for k, p in enumerate(ps))
                    call = '%s.Bcl(%s, "%s", %s, new object[] { %s }, out e)' % (
                        CS_RT, ity, name, self_expr, ", ".join("a%d" % k for k in range(len(ps))))
                    out.append("%s%s %s.%s(%s) { %s }" % (ind, cs_render(ret, ctx), iname, name, decl,
                                                         cs_relay_body(call, ret, ctx, value)))
                continue
            it = model[iref[1]]
            # Mêmes arités que la déclaration de l'interface (cs_exact_first, members) : un
            # paramètre optionnel y déclare aussi `F(int)`, que la classe relais doit fournir
            # (CS0535 sinon : noteur cassé pour toute interface à paramètre optionnel).
            done = set()
            for m, n in cs_exact_first(it["methods"]):
                if m["static"]:
                    continue
                ret = cs_subst(m["ret"], iref[2])
                ps = [cs_subst(p, iref[2]) for p, _ in m["params"]]
                if ret is None or None in ps or not cs_ok(ret, model) or not all(cs_ok(p, model) for p in ps):
                    continue
                ps = ps[:n]
                mctx = ctx.with_method([g for g, _ in m["gparams"]])
                sig = (m["name"], len(m["gparams"]), tuple(cs_render(p, mctx) for p in ps))
                if sig in done:
                    continue
                done.add(sig)
                decl = ", ".join("%s a%d" % (cs_render(p, mctx), k) for k, p in enumerate(ps))
                mg = ("%s.Mg(%s)" % (CS_RT, ", ".join("typeof(@%s)" % g for g, _ in m["gparams"]))
                      if m["gparams"] else "null")
                call = '%s.Appel(%s, "%d", %s, %s, new object[] { %s }, out e)' % (
                    CS_RT, ity, m["tok"], mg, self_expr, ", ".join("a%d" % k for k in range(len(ps))))
                out.append("%s%s %s.@%s%s(%s) { %s }" % (
                    ind, cs_render(ret, mctx), iname, m["name"], cs_gdecl(m["gparams"]), decl,
                    cs_relay_body(call, ret, mctx, value)))
            for p in it["props"]:
                if p["static"]:
                    continue
                typ = cs_subst(p["type"], iref[2])
                idx = [cs_subst(q, iref[2]) for q, _ in p["params"]]
                if typ is None or None in idx or not cs_ok(typ, model) or not all(cs_ok(q, model) for q in idx):
                    continue
                head = ("this[%s]" % ", ".join("%s a%d" % (cs_render(q, ctx), k) for k, q in enumerate(idx))
                        if idx else "@" + p["name"])
                parts = []
                names = ["a%d" % k for k in range(len(idx))]
                if p["get"] is not None:
                    call = '%s.Appel(%s, "%d", null, %s, new object[] { %s }, out e)' % (
                        CS_RT, ity, p["get"], self_expr, ", ".join(names))
                    parts.append("get { %s }" % cs_relay_body(call, typ, ctx, value))
                if p["set"] is not None:
                    call = '%s.Appel(%s, "%d", null, %s, new object[] { %s }, out e)' % (
                        CS_RT, ity, p["set"], self_expr, ", ".join(names + ["value"]))
                    parts.append("set { %s }" % cs_relay_body(call, "void", ctx, value))
                out.append("%s%s %s.%s { %s }" % (ind, cs_render(typ, ctx), iname, head, " ".join(parts)))
        return out

    def render_type(tid, ind):
        t = model[tid]
        tnames = [n for n, _ in t["gparams"]]
        ctx = CsCtx(model, tnames)
        own = t["gparams"][t["own_from"]:]
        lines = ["%s[global::MooditRt.MooditT(%d)]" % (ind, tid)]
        if t["kind"] == "enum":
            if t["flags_enum"]:
                lines.append("%s[global::System.Flags]" % ind)
            under = t["underlying"] if isinstance(t["underlying"], str) else "int"
            lines.append("%spublic enum @%s : %s {" % (ind, t["name"], under))
            lines.append(",\n".join("%s    @%s = %s" % (ind, n, v) for n, v in t["literals"]))
            lines.append(ind + "}")
            return lines
        ifaces = [i for i in t["ifaces"] if cs_ok(i, model)]
        if t["kind"] == "interface":
            heads = [cs_render(i, ctx) for i in ifaces]
            lines.append("%spublic interface @%s%s%s%s {" % (
                ind, t["name"], cs_gdecl(own, variance=True), (" : " + ", ".join(heads)) if heads else "",
                cs_constraints(own)))
            lines.extend(members(t, ctx, ind + "    "))
            lines.append(ind + "}")
            # Implémentation relais, pour un objet rendu par le code soumis de cette interface.
            full = t["gparams"]
            ictx = CsCtx(model, [n for n, _ in full])
            impl = ["[global::MooditRt.MooditImplDe(%d)]" % tid,
                    "public sealed class MooditImpl_%d%s : global::MooditRt.MooditObjet, %s {" % (
                        tid, cs_gdecl(full), cs_render(cs_self_ref(t), ictx))]
            impl.append("    internal MooditImpl_%d(global::MooditRt.MooditPoignee p) : base(p) { }" % tid)
            impl.extend(explicit_impls([cs_self_ref(t)] + ifaces, ictx, "    ", '"o" + MooditH', False))
            impl.append("}")
            impls.append("\n".join(impl))
            return lines
        b = t["base"]
        if t.get("exception") and not (b is not None and b[0] == "t" and b[1] in model
                                       and model[b[1]].get("exception")):
            # Classe d'EXCEPTION racine (sa mère est de la bibliothèque) : un vrai type
            # d'exception chez le noteur, que le harnais peut lever et ATTRAPER — le noteur relance
            # celle que lève le code soumis (MooditRpc.Leve), par sa poignée —, ET un objet relayé
            # (IMooditObjet) : ses membres, son Message, son égalité vont au code soumis. Une
            # exception qui en dérive suit le chemin ordinaire (sa mère est ce bouchon).
            mod = "abstract " if t["abstract"] else "sealed " if t["sealed"] else ""
            lines.append("%spublic %sclass @%s%s : global::%s, global::MooditRt.IMooditObjet%s {" % (
                ind, mod, t["name"], cs_gdecl(own), t["exception"], cs_constraints(own)))
            lines.extend("%s    %s" % (ind, x) for x in (
                "internal readonly int MooditH;",
                "int global::MooditRt.IMooditObjet.MooditPoigneeH { get { return MooditH; } }",
                "internal @%s(global::MooditRt.MooditPoignee p) { MooditH = p.H; "
                "global::MooditRt.MooditRpc.Enregistre(p.H, this); }" % t["name"],
                "public override string Message { get { return global::MooditRt.MooditRpc.R<string>("
                'global::MooditRt.MooditRpc.Objet("msg", "o" + MooditH, null)); } }',
                "public override bool Equals(object o) { return global::MooditRt.MooditRpc.R<bool>("
                'global::MooditRt.MooditRpc.Objet("eq", "o" + MooditH, o)); }',
                "public override int GetHashCode() { return global::MooditRt.MooditRpc.R<int>("
                'global::MooditRt.MooditRpc.Objet("hash", "o" + MooditH, null)); }',
                "public override string ToString() { return global::MooditRt.MooditRpc.R<string>("
                'global::MooditRt.MooditRpc.Objet("str", "o" + MooditH, null)); }'))
            lines.extend(members(t, ctx, ind + "    "))
            for child in sorted(children.get(tid, ())):
                lines.extend(render_type(child, ind + "    "))
            lines.append(ind + "}")
            return lines
        static = t["kind"] == "class" and t["abstract"] and t["sealed"]
        if t["kind"] == "struct":
            heads = ["global::MooditRt.IMooditValeur"] + [cs_render(i, ctx) for i in ifaces]
            lines.append("%spublic struct @%s%s : %s%s {" % (ind, t["name"], cs_gdecl(own), ", ".join(heads),
                                                            cs_constraints(own)))
            lines.append("%s    internal string __mooditS;" % ind)
            lines.append("%s    string global::MooditRt.IMooditValeur.MooditEtat { get { return __mooditS; } }"
                         % ind)
        elif static:
            lines.append("%spublic static class @%s%s%s {" % (ind, t["name"], cs_gdecl(own), cs_constraints(own)))
        else:
            base = t["base"] if t["base"] is not None and cs_ok(t["base"], model) and t["base"][0] == "t" \
                and model[t["base"][1]]["kind"] == "class" else None
            heads = [cs_render(base, ctx) if base else "global::MooditRt.MooditObjet"] + \
                [cs_render(i, ctx) for i in ifaces]
            mod = "abstract " if t["abstract"] else "sealed " if t["sealed"] else ""
            lines.append("%spublic %sclass @%s%s : %s%s {" % (ind, mod, t["name"], cs_gdecl(own), ", ".join(heads),
                                                             cs_constraints(own)))
            lines.append("%s    internal @%s(global::MooditRt.MooditPoignee p) : base(p) { }" % (ind, t["name"]))
            if t["abstract"]:
                lines.append("%s    [global::MooditRt.MooditImplDe(%d)]" % (ind, tid))
                lines.append("%s    public sealed class MooditImpl : %s {" % (ind, cs_render(cs_self_ref(t), ctx)))
                lines.append("%s        internal MooditImpl(global::MooditRt.MooditPoignee p) : base(p) { }" % ind)
                lines.append(ind + "    }")
        lines.extend(members(t, ctx, ind + "    "))
        for child in sorted(children.get(tid, ())):
            lines.extend(render_type(child, ind + "    "))
        lines.append(ind + "}")
        return lines

    by_ns = {}
    for tid in sorted(children.get(None, ())):
        by_ns.setdefault(model[tid]["ns"], []).append(tid)
    chunks = []
    for ns in sorted(by_ns):
        if ns:
            body = []
            for tid in by_ns[ns]:
                body.extend(render_type(tid, "    "))
            chunks.append("namespace %s {\n%s\n}" % (".".join("@" + p for p in ns.split(".")), "\n".join(body)))
        else:
            for tid in by_ns[ns]:
                chunks.append("\n".join(render_type(tid, "")))
    return "\n\n".join(chunks + impls)


def cs_model_namespaces(model):
    """Espaces de noms des types de premier niveau du code soumis. PURE."""
    return sorted({t["ns"] for t in model.values() if t["outer"] is None and t["ns"]})


def cs_model_size(model):
    """(entrées, paramètres) que les bouchons relaieront : membres de chaque type, arités
    réduites, et implémentations explicites des interfaces, recopiées dans CHAQUE classe qui les
    implémente (héritées comprises). Compté AVANT la génération (check_relayed_params). PURE."""
    def iface_members(iref):
        if not cs_ok(iref, model):
            return 0, 0
        if iref[0] == "i":
            found = CS_KEPT[(iref[1], len(iref[2]))][1]
            return len(found), sum(len(ps) for _r, _n, ps in found)
        it = model[iref[1]]
        # Chaque arité réduite d'une méthode à paramètres optionnels a son implémentation
        # explicite (explicit_impls) : comptée comme une entrée.
        arities = [n for m in it["methods"] for n in cs_arities(m["params"])]
        return (len(arities) + len(it["props"]),
                sum(arities) + sum(len(p["params"]) + 1 for p in it["props"]))

    entries = params = 0
    for t in model.values():
        for c in t["ctors"]:
            for n in cs_arities(c["params"]):
                entries, params = entries + 1, params + n
        for m in t["methods"]:
            for n in cs_arities(m["params"]):
                entries, params = entries + 1, params + n
        entries += len(t["props"]) + len(t["fields"]) + len(t["literals"])
        params += sum(len(p["params"]) + 1 for p in t["props"]) + len(t["fields"])
        if t["kind"] != "enum":
            for iref in t["ifaces"] + ([cs_self_ref(t)] if t["kind"] == "interface" else []):
                e, p = iface_members(iref)
                entries, params = entries + e, params + p
    return entries, params


def cs_model_has_api(model):
    """Le code soumis a-t-il au moins un membre relayable (méthode, propriété, champ) ? Un
    constructeur SEUL — l'implicite d'une classe vide — n'expose rien que le harnais puisse
    comparer, comme en Java. PURE."""
    return any(t["methods"] or t["props"] or t["fields"] for t in model.values())


# Runtime du NOTEUR (espace de noms à part, `using` à l'intérieur : les bouchons portent, au
# niveau global, les noms choisis par l'étudiant ; cf. cs_server_source).
CS_RUNTIME = r"""namespace MooditRt {
using global::System;
using global::System.Collections.Generic;
using global::System.Globalization;
using global::System.Reflection;

public sealed class MooditPoignee {
    public readonly int H;
    public MooditPoignee(int h) { H = h; }
}

// Identifiant (jeton de métadonnées du code soumis) de chaque bouchon, et implémentation relais
// d'une interface ou d'une classe abstraite, pour un objet que le code soumis rend.
[AttributeUsage(AttributeTargets.All, Inherited = false)]
public sealed class MooditT : Attribute {
    public readonly int Id;
    public MooditT(int id) { Id = id; }
}

[AttributeUsage(AttributeTargets.All, Inherited = false)]
public sealed class MooditImplDe : Attribute {
    public readonly int Id;
    public MooditImplDe(int id) { Id = id; }
}

// Bouchon d'une STRUCTURE : il porte l'état sérialisé de la valeur, et une copie du bouchon
// copie la valeur (sémantique de valeur de C#, sans relecture).
public interface IMooditValeur {
    string MooditEtat { get; }
}

// Objet relayé par poignée : MooditObjet, ou bouchon d'une classe d'EXCEPTION (qui dérive, lui,
// de l'exception de la bibliothèque, pour que le harnais puisse l'attraper).
public interface IMooditObjet {
    int MooditPoigneeH { get; }
}

// Racine des bouchons de CLASSE : poignée de l'objet chez l'étudiant ; égalité, hachage et texte
// relayés au code soumis (Equals redéfini, ou identité).
public abstract class MooditObjet : IMooditObjet {
    internal readonly int MooditH;

    int IMooditObjet.MooditPoigneeH { get { return MooditH; } }

    internal MooditObjet(MooditPoignee p) {
        MooditH = p.H;
        MooditRpc.Enregistre(p.H, this);
    }

    public override bool Equals(object o) {
        return MooditRpc.R<bool>(MooditRpc.Objet("eq", "o" + MooditH, o));
    }

    public override int GetHashCode() {
        return MooditRpc.R<int>(MooditRpc.Objet("hash", "o" + MooditH, null));
    }

    public override string ToString() {
        return MooditRpc.R<string>(MooditRpc.Objet("str", "o" + MooditH, null));
    }
}

// Objet rendu par le code soumis d'un type que le noteur n'a pas en bouchon.
public sealed class MooditOpaque : MooditObjet {
    internal MooditOpaque(MooditPoignee p) : base(p) { }
}

public static class MooditRpc {
    static readonly CultureInfo INV = CultureInfo.InvariantCulture;
    static readonly global::System.Security.Cryptography.RandomNumberGenerator ALEA =
        global::System.Security.Cryptography.RandomNumberGenerator.Create();
    static readonly Dictionary<int, IMooditObjet> CONNUS = new Dictionary<int, IMooditObjet>();
    static Dictionary<int, Type> TYPES;
    static Dictionary<int, Type> IMPLS;

    // Mêmes codecs que le serveur : une chaîne ne voyage qu'en hexadécimal (unités UTF-16).
    public static string Hexe(string s) {
        if (s == null) { return "N"; }
        var sb = new global::System.Text.StringBuilder("H");
        foreach (char c in s) { sb.Append(((int) c).ToString("x4")); }
        return sb.ToString();
    }

    public static string Dehexe(string v) {
        v = (v ?? "").Trim();
        if (v == "N") { return null; }
        if (!v.StartsWith("H")) { return v; }
        char[] unites = new char[(v.Length - 1) / 4];
        for (int i = 0; i < unites.Length; i++) {
            unites[i] = (char) Convert.ToUInt16(v.Substring(1 + i * 4, 4), 16);
        }
        return new string(unites);
    }

    public static string Id() {
        byte[] brut = new byte[8];
        ALEA.GetBytes(brut);
        return BitConverter.ToString(brut).Replace("-", "");
    }

    public static void Enregistre(int h, IMooditObjet o) {
        CONNUS[h] = o;
    }

    static void Inventorie() {
        if (TYPES != null) { return; }
        TYPES = new Dictionary<int, Type>();
        IMPLS = new Dictionary<int, Type>();
        foreach (Type t in typeof(MooditRpc).Assembly.GetTypes()) {
            foreach (object a in t.GetCustomAttributes(false)) {
                if (a is MooditT) { TYPES[((MooditT) a).Id] = t; }
                if (a is MooditImplDe) { IMPLS[((MooditImplDe) a).Id] = t; }
            }
        }
    }

    static int IdDe(Type d) {
        foreach (object a in d.GetCustomAttributes(typeof(MooditT), false)) { return ((MooditT) a).Id; }
        return -1;
    }

    // Jeton de fil d'un type du HARNAIS (argument de type d'un générique).
    public static string Tok(Type t) {
        if (t == typeof(int)) { return "int"; }
        if (t == typeof(long)) { return "long"; }
        if (t == typeof(double)) { return "double"; }
        if (t == typeof(bool)) { return "bool"; }
        if (t == typeof(string)) { return "string"; }
        if (t == typeof(char)) { return "char"; }
        if (t == typeof(float)) { return "float"; }
        if (t == typeof(short)) { return "short"; }
        if (t == typeof(byte)) { return "byte"; }
        if (t == typeof(sbyte)) { return "sbyte"; }
        if (t == typeof(ushort)) { return "ushort"; }
        if (t == typeof(uint)) { return "uint"; }
        if (t == typeof(ulong)) { return "ulong"; }
        if (t == typeof(decimal)) { return "decimal"; }
        if (t == typeof(object)) { return "object"; }
        Type u = Nullable.GetUnderlyingType(t);
        if (u != null) { return "?" + Tok(u); }
        Type d = t.IsGenericType ? t.GetGenericTypeDefinition() : t;
        string tete;
        int id = IdDe(d);
        if (id >= 0) {
            tete = "@" + id;
        } else if (d == typeof(IComparable) || d == typeof(IComparable<>)) {
            tete = "#IComparable";
        } else if (d == typeof(IEquatable<>)) {
            tete = "#IEquatable";
        } else if (d == typeof(IDisposable)) {
            tete = "#IDisposable";
        } else if (d == typeof(ICloneable)) {
            tete = "#ICloneable";
        } else if (d == typeof(global::System.Collections.IComparer) || d == typeof(IComparer<>)) {
            tete = "#IComparer";
        } else if (d == typeof(IEqualityComparer<>)) {
            tete = "#IEqualityComparer";
        } else {
            throw new NotSupportedException("type non transportable : " + t.Name);
        }
        if (!t.IsGenericType) { return tete; }
        var parts = new List<string>();
        foreach (Type a in t.GetGenericArguments()) { parts.Add(Tok(a)); }
        return tete + "[" + string.Join(",", parts.ToArray()) + "]";
    }

    public static string Mg(params Type[] ts) {
        var parts = new List<string>();
        foreach (Type t in ts) { parts.Add(Tok(t)); }
        return string.Join("~", parts.ToArray());
    }

    static Type TypeDe(string s, ref int i) {
        if (s[i] == '?') { i++; return typeof(Nullable<>).MakeGenericType(TypeDe(s, ref i)); }
        int debut = i;
        while (i < s.Length && s[i] != '[' && s[i] != ',' && s[i] != ']') { i++; }
        string tete = s.Substring(debut, i - debut);
        var args = new List<Type>();
        if (i < s.Length && s[i] == '[') {
            i++;
            while (true) {
                args.Add(TypeDe(s, ref i));
                if (s[i] == ',') { i++; continue; }
                i++;
                break;
            }
        }
        Type t;
        if (tete.StartsWith("@")) {
            Inventorie();
            if (!TYPES.TryGetValue(int.Parse(tete.Substring(1), INV), out t)) { return null; }
        } else {
            switch (tete) {
                case "int": return typeof(int);
                case "long": return typeof(long);
                case "double": return typeof(double);
                case "bool": return typeof(bool);
                case "string": return typeof(string);
                case "char": return typeof(char);
                case "float": return typeof(float);
                case "short": return typeof(short);
                case "byte": return typeof(byte);
                case "sbyte": return typeof(sbyte);
                case "ushort": return typeof(ushort);
                case "uint": return typeof(uint);
                case "ulong": return typeof(ulong);
                case "decimal": return typeof(decimal);
                case "object": return typeof(object);
                case "#IComparable": t = args.Count == 0 ? typeof(IComparable) : typeof(IComparable<>); break;
                case "#IEquatable": t = typeof(IEquatable<>); break;
                case "#IDisposable": t = typeof(IDisposable); break;
                case "#ICloneable": t = typeof(ICloneable); break;
                case "#IComparer": t = args.Count == 0 ? typeof(global::System.Collections.IComparer) : typeof(IComparer<>); break;
                case "#IEqualityComparer": t = typeof(IEqualityComparer<>); break;
                default: return null;
            }
        }
        if (args.Count == 0) { return t; }
        foreach (Type a in args) { if (a == null) { return null; } }
        return t.MakeGenericType(args.ToArray());
    }

    static Type TypeDe(string s) {
        int i = 0;
        try {
            return TypeDe(s, ref i);
        } catch (Exception) {
            return null;
        }
    }

    // Argument → jeton du fil, d'après son type à l'exécution.
    public static string Val(object v) {
        if (v == null) { return "N"; }
        if (v is string) { return Hexe((string) v); }
        if (v is int) { return "i" + ((int) v).ToString(INV); }
        if (v is long) { return "l" + ((long) v).ToString(INV); }
        // « G17 » / « G9 » : aller-retour exact (le format « G » par défaut ne le garantit pas).
        if (v is double) { return "d" + ((double) v).ToString("G17", INV); }
        if (v is float) { return "f" + ((float) v).ToString("G9", INV); }
        if (v is bool) { return (bool) v ? "b1" : "b0"; }
        if (v is char) { return "c" + ((int) (char) v).ToString(INV); }
        if (v is short) { return "s" + ((short) v).ToString(INV); }
        if (v is byte) { return "y" + ((byte) v).ToString(INV); }
        if (v is sbyte) { return "Y" + ((sbyte) v).ToString(INV); }
        if (v is ushort) { return "w" + ((ushort) v).ToString(INV); }
        if (v is uint) { return "u" + ((uint) v).ToString(INV); }
        if (v is ulong) { return "U" + ((ulong) v).ToString(INV); }
        if (v is decimal) { return "m" + ((decimal) v).ToString(INV); }
        if (v is IMooditObjet) { return "o" + ((IMooditObjet) v).MooditPoigneeH; }
        if (v is IMooditValeur) { return "v" + Tok(v.GetType()) + ":" + (((IMooditValeur) v).MooditEtat ?? ""); }
        Type t = v.GetType();
        if (t.IsEnum && IdDe(t) >= 0) { return "e" + Tok(t) + ":" + Convert.ToInt64(v, INV).ToString(INV); }
        throw new NotSupportedException("valeur non transportable vers le code soumis : " + t.Name);
    }

    // Jeton du fil → valeur, objet du code soumis compris (même poignée, même bouchon).
    public static object Lit(string v) {
        if (v == "N") { return null; }
        char tag = v[0];
        string r = v.Substring(1);
        switch (tag) {
            case 'H': return Dehexe(v);
            case 'i': return int.Parse(r, INV);
            case 'l': return long.Parse(r, INV);
            case 'd': return double.Parse(r, INV);
            case 'f': return float.Parse(r, INV);
            case 'b': return r == "1";
            case 'c': return (char) int.Parse(r, INV);
            case 's': return short.Parse(r, INV);
            case 'y': return byte.Parse(r, INV);
            case 'Y': return sbyte.Parse(r, INV);
            case 'w': return ushort.Parse(r, INV);
            case 'u': return uint.Parse(r, INV);
            case 'U': return ulong.Parse(r, INV);
            case 'm': return decimal.Parse(r, INV);
            case 'e': {
                int deux = r.IndexOf(':');
                Type et = TypeDe(r.Substring(0, deux));
                long n = long.Parse(r.Substring(deux + 1), INV);
                return et == null ? (object) n : Enum.ToObject(et, n);
            }
            case 'v': {
                int deux = r.IndexOf(':');
                Type st = TypeDe(r.Substring(0, deux));
                if (st == null) { throw new NotSupportedException("structure sans bouchon"); }
                object boite = Activator.CreateInstance(st);
                st.GetField("__mooditS", BindingFlags.NonPublic | BindingFlags.Instance)
                        .SetValue(boite, r.Substring(deux + 1));
                return boite;
            }
            case 'o': {
                int deux = r.IndexOf(':');
                int h = int.Parse(deux < 0 ? r : r.Substring(0, deux), INV);
                IMooditObjet connu;
                if (CONNUS.TryGetValue(h, out connu)) { return connu; }
                Type t = deux < 0 ? null : TypeDe(r.Substring(deux + 1));
                if (t != null && (t.IsAbstract || t.IsInterface)) {
                    Type d = t.IsGenericType ? t.GetGenericTypeDefinition() : t;
                    Type impl;
                    Inventorie();
                    if (IMPLS.TryGetValue(IdDe(d), out impl)) {
                        t = t.IsGenericType ? impl.MakeGenericType(t.GetGenericArguments()) : impl;
                    } else {
                        t = null;
                    }
                }
                if (t == null || !typeof(IMooditObjet).IsAssignableFrom(t)) {
                    return new MooditOpaque(new MooditPoignee(h));
                }
                return Activator.CreateInstance(t, BindingFlags.NonPublic | BindingFlags.Instance, null,
                        new object[] { new MooditPoignee(h) }, INV);
            }
        }
        throw new NotSupportedException("reponse illisible");
    }

    public static T R<T>(object o) {
        if (o == null) {
            if (typeof(T).IsValueType && Nullable.GetUnderlyingType(typeof(T)) == null) {
                throw new InvalidCastException("null rendu pour " + typeof(T).Name);
            }
            return default(T);
        }
        if (o is T) { return (T) o; }
        Type c = Nullable.GetUnderlyingType(typeof(T)) ?? typeof(T);
        return (T) Convert.ChangeType(o, c, INV);
    }

    public static string SoiV(string ty, string etat) {
        return "v" + ty + ":" + (etat ?? "");
    }

    static string Requete(string corps, object[] args) {
        var sb = new global::System.Text.StringBuilder(corps);
        if (args != null) {
            foreach (object a in args) { sb.Append('|').Append(Val(a)); }
        }
        return sb.ToString();
    }

    // Une requête, sa réponse : « valeur » et « état » (structure : nouvel état de `this`).
    // Champs STRUCTURE d'objets rendus par référence (`r.P.Y = 4`, cf. cs_stub_source) : leur
    // copie locale est réécrite au serveur, si elle a changé, avant chaque requête — la suite
    // du harnais voit le champ modifié, comme dans le programme direct.
    static readonly Dictionary<string, Action> ATTENTE = new Dictionary<string, Action>();
    static bool VIDANGE;

    public static void Attend(string cle, Action vidange) {
        ATTENTE[cle] = vidange;
    }

    public static string EtatDe(object v) {
        return v is IMooditValeur ? ((IMooditValeur) v).MooditEtat : null;
    }

    static void Vide() {
        if (VIDANGE || ATTENTE.Count == 0) { return; }
        VIDANGE = true;
        try {
            foreach (Action a in new List<Action>(ATTENTE.Values)) { a(); }
        } finally {
            VIDANGE = false;
        }
    }

    static string[] Echange(string corps) {
        Vide();
        string id = Id();
        // Saut de ligne AVANT la requête : un Console.Write du harnais sans fin de ligne s'y collait.
        global::System.IO.TextWriter canal = CANAL ?? Console.Out;
        canal.Write("\n" + id + "|" + corps + "\n");
        canal.Flush();
        string ligne;
        while ((ligne = Console.In.ReadLine()) != null) {
            string[] parts = ligne.Split(new char[] { '|' }, 4);
            if (parts.Length < 3 || parts[0] != id) { continue; }   // bruit, ou devancement
            if (parts[1] == "absent") {
                Erreur().WriteLine("[MOODIT] api absente : " + parts[2]);
                Environment.Exit(3);
            }
            if (parts[1] == "err" && parts.Length == 4) {
                // Exception du code soumis : relancée chez le noteur, du même type (bouchon
                // d'exception du code soumis, ou type de la bibliothèque) — le harnais peut
                // l'attraper, comme en direct ; ses réussites sont contre-vérifiées
                // (harness_catches).
                throw Leve(parts[2], parts[3]);
            }
            if (parts[1] != "ok" || parts.Length < 4) {
                Erreur().WriteLine("[MOODIT] appel refuse par le code soumis");
                Environment.Exit(3);
            }
            return parts;
        }
        Erreur().WriteLine("[MOODIT] processus etudiant termine");
        Environment.Exit(3);
        return null;
    }

    static Exception Leve(string ty, string msg) {
        string[] p = ty.Split(new char[] { ',' }, 2);
        if (p.Length == 2) {
            // L'exception du code soumis elle-même, par sa poignée (bouchon d'exception : ses
            // membres sont relayés, son Message aussi).
            if (p[1].StartsWith("o")) {
                try {
                    Exception x = Lit(p[1]) as Exception;
                    if (x != null) { return x; }
                } catch (Exception) { }
            }
            Type bt = p[0].StartsWith("System.") ? Type.GetType(p[0], false) : null;
            if (bt != null && typeof(Exception).IsAssignableFrom(bt) && !bt.IsAbstract && !bt.ContainsGenericParameters) {
                // (paramName, message) : le constructeur à une chaîne y prend le NOM du paramètre.
                object[] a = bt == typeof(ArgumentNullException) || bt == typeof(ArgumentOutOfRangeException)
                        ? new object[] { null, msg } : new object[] { msg };
                try { return (Exception) Activator.CreateInstance(bt, a); } catch (Exception) { }
            }
        }
        return new Exception(msg);
    }

    public static MooditPoignee Nouvelle(string ty, string ctor, object[] args) {
        string[] r = Echange(Requete("new|" + ty + "|" + ctor, args));
        string v = r[2];
        int deux = v.IndexOf(':');
        return new MooditPoignee(int.Parse(v.Substring(1, (deux < 0 ? v.Length : deux) - 1), INV));
    }

    public static string NouvelleValeur(string ty, string ctor, object[] args) {
        string[] r = Echange(Requete("new|" + ty + "|" + ctor, args));
        string v = r[2];
        return v.Substring(v.IndexOf(':') + 1);
    }

    static object Fin(string[] r, out string etat) {
        etat = r[3] == "-" ? null : r[3];
        return Lit(r[2]);
    }

    public static object Appel(string ty, string membre, string mg, string soi, object[] args, out string etat) {
        return Fin(Echange(Requete("call|" + ty + "|" + membre + "|" + (mg ?? "-") + "|" + soi, args)), out etat);
    }

    public static object Lire(string ty, string champ, string soi, out string etat) {
        return Fin(Echange("get|" + ty + "|" + champ + "|-|" + soi), out etat);
    }

    public static object Ecrire(string ty, string champ, string soi, object valeur, out string etat) {
        return Fin(Echange(Requete("set|" + ty + "|" + champ + "|-|" + soi, new object[] { valeur })), out etat);
    }

    public static object Bcl(string ty, string nom, string soi, object[] args, out string etat) {
        return Fin(Echange(Requete("bcl|" + ty + "|" + nom + "|" + soi, args)), out etat);
    }

    public static object Objet(string verbe, string soi, object arg) {
        string etat;
        return Fin(Echange(Requete(verbe + "|" + soi, verbe == "eq" ? new object[] { arg } : null)), out etat);
    }

    // Canal des requêtes et flux d'erreur RÉELS du NOTEUR, saisis avant le harnais : son
    // `Console.Out` pointe ensuite vers TextWriter.Null — un Console.WriteLine de débogage du
    // prof (« ATTENDU 42 ») partait sinon dans le tube du processus étudiant, qui pouvait le
    // lire ; un `Console.SetError` du harnais ne détourne plus le nonce.
    static global::System.IO.TextWriter CANAL;
    static global::System.IO.TextWriter ERREUR;

    static global::System.IO.TextWriter Erreur() { return ERREUR ?? Console.Error; }

    public static int Verdict(Func<bool> harnais, string nonce) {
        CANAL = Console.Out;
        ERREUR = Console.Error;
        Console.SetOut(global::System.IO.TextWriter.Null);
        bool ok;
        try {
            ok = harnais();
        } catch (Exception e) {
            // Texte relaye SANS saut de ligne, comme les autres noteurs : il peut porter
            // des octets choisis par l etudiant, et une ligne fabriquee est la matiere
            // premiere d une forge.
            // BORNE (GRADER_RELAY_CAP) : le message d un Parse de bouchon peut citer la valeur
            // rendue par le code soumis. Borne en unites UTF-16, sans separer une paire de
            // substituts (un haut substitut orphelin sortait en caractere de remplacement).
            string moodit_msg = e.Message ?? "";
            if (moodit_msg.Length > 4096) {
                int moodit_fin = char.IsHighSurrogate(moodit_msg[4095]) ? 4095 : 4096;
                moodit_msg = moodit_msg.Substring(0, moodit_fin) + "...(message tronque)";
            }
            Erreur().WriteLine("[MOODIT] harnais: "
                + moodit_msg.Replace((char) 10, ' ').Replace((char) 13, ' '));
            ok = false;
        }
        if (ok) {
            // Echec d ecriture IGNORE (stderr, grader.err, sur le tmpfs plein du noteur) : mono
            // leve une IOException non attrapee, sortie 1 au lieu de 0, et le cas sortait « Le
            // harnais a renvoye faux » au lieu d un cas interrompu (cf. grader_output_lost).
            try {
                Erreur().WriteLine();
                Erreur().WriteLine(nonce);
                Erreur().Flush();
            } catch (Exception) {
            }
            return 0;
        }
        return 1;
    }
}

}
"""


def cs_main_type(model, harness_code):
    """Classe PRINCIPALE : la classe non générique, de premier niveau, que le harnais nomme
    devant un point (`Solution.F(…)`) — `Solution` si elle en est, sinon la première dans l'ordre
    du code soumis. None si le harnais n'en nomme aucune. PURE (testée)."""
    text = cs_strip_comments(harness_code or "")
    named = set()
    i, n = 0, len(text)
    while i < n:
        if text[i].isalpha() or text[i] == "_":
            j = i
            while j < n and (text[j].isalnum() or text[j] == "_"):
                j += 1
            k = j
            while k < n and text[k] in " \t\r\n":
                k += 1
            if k < n and text[k] == "." and (i == 0 or text[i - 1] != "."):
                named.add(text[i:j])
            i = j
        else:
            i += 1
    candidates = [t for t in model.values() if t["kind"] in ("class", "struct") and t["outer"] is None
                  and not t["gparams"] and t["name"] in named]
    for t in candidates:
        if t["name"] == "Solution":
            return t["id"]
    return candidates[0]["id"] if candidates else None


def cs_grader_source(harness_code, nonce, model=None):
    """Programme NOTEUR C# : runtime, bouchons de tout le code soumis, harnais booléen et nonce.
    PURE (testée). Les espaces de noms du code soumis sont importés : le harnais écrit `Rect`
    pour `Quiz.Rect`, comme dans le programme direct."""
    model = model or {}
    usings = "".join("using %s;\n" % ".".join("@" + p for p in ns.split("."))
                     for ns in cs_model_namespaces(model))
    return ("using System;\nusing System.IO;\n" + usings + "\n" + CS_RUNTIME + "\n\n"
            + cs_stub_source(model, cs_main_type(model, harness_code))
            + "\n\npublic static class MooditGrader {\n    static bool Harnais() {\n"
            + harness_verbatim(harness_code)
            + "\n    }\n\n    public static int Main(string[] args) {\n"
            + "        return global::MooditRt.MooditRpc.Verdict(Harnais, \"" + nonce + "\");\n    }\n}\n")


# Programme ÉTUDIANT C# : son code (compilé à côté) + aiguillage par réflexion. Dans son espace de
# noms, `using` à l'intérieur : une classe soumise `Type`, `Console` ou `Exception` ne prend pas
# la place de celle de System. Il ne nomme AUCUN type soumis : il les trouve par réflexion.
CS_SERVER_SOURCE = r"""namespace MooditSrv {
using global::System;
using global::System.Collections.Generic;
using global::System.Globalization;
using global::System.Reflection;
using global::System.Text;

public class MooditAbsent : Exception {
    public MooditAbsent(string nom) : base(nom) { }
}

// Identité d'objet (même objet, même poignée) : l'égalité redéfinie par le code soumis ne doit
// pas confondre deux objets distincts, ni s'exécuter pendant une recherche dans la table.
sealed class MooditIdentite : IEqualityComparer<object> {
    public new bool Equals(object a, object b) { return ReferenceEquals(a, b); }
    public int GetHashCode(object o) {
        return global::System.Runtime.CompilerServices.RuntimeHelpers.GetHashCode(o);
    }
}

public static class MooditServer {
    static readonly Module MODULE = typeof(MooditServer).Module;
    static readonly CultureInfo INV = CultureInfo.InvariantCulture;
    // Objets du code soumis : le noteur n'en connaît que la poignée.
    static readonly List<object> OBJETS = new List<object>();
    static readonly Dictionary<object, int> POIGNEES = new Dictionary<object, int>(new MooditIdentite());
    const BindingFlags DECLARES = BindingFlags.Public | BindingFlags.NonPublic
            | BindingFlags.Instance | BindingFlags.Static | BindingFlags.DeclaredOnly;
    const BindingFlags CHAMPS = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance;

    // ───────────── Codecs ─────────────
    public static string Hexe(string s) {
        if (s == null) { return "N"; }
        var sb = new StringBuilder("H");
        foreach (char c in s) { sb.Append(((int) c).ToString("x4")); }
        return sb.ToString();
    }

    static string Texte(string hex) {
        char[] unites = new char[hex.Length / 4];
        for (int i = 0; i < unites.Length; i++) {
            unites[i] = (char) Convert.ToUInt16(hex.Substring(i * 4, 4), 16);
        }
        return new string(unites);
    }

    static string EnHex(string s) {
        var sb = new StringBuilder();
        foreach (char c in s) { sb.Append(((int) c).ToString("x4")); }
        return sb.ToString();
    }

    // Type du CODE SOUMIS (ce module, hors de ce serveur), nommable par le noteur.
    // Première base d'un type qui n'est pas du code soumis (une exception de la bibliothèque).
    static Type BaseBcl(Type t) {
        while (t != null && Soumis(t)) { t = t.BaseType; }
        return t ?? typeof(Exception);
    }

    static bool Soumis(Type t) {
        if (t == null || t.IsGenericParameter || t.Module != MODULE) { return false; }
        if (t.IsGenericType && !t.IsGenericTypeDefinition) { t = t.GetGenericTypeDefinition(); }
        Type haut = t;
        while (haut.DeclaringType != null) { haut = haut.DeclaringType; }
        string ns = haut.Namespace ?? "";
        if (ns == "MooditSrv" || ns.StartsWith("MooditSrv.")) { return false; }
        if (typeof(Delegate).IsAssignableFrom(t)) { return false; }
        for (Type c = t; c != null; c = c.DeclaringType) {
            if (c.Name.IndexOf('<') >= 0) { return false; }    // engendré par le compilateur
        }
        return true;
    }

    static string Prim(Type t) {
        if (t == typeof(int)) { return "int"; }
        if (t == typeof(long)) { return "long"; }
        if (t == typeof(double)) { return "double"; }
        if (t == typeof(bool)) { return "bool"; }
        if (t == typeof(string)) { return "string"; }
        if (t == typeof(char)) { return "char"; }
        if (t == typeof(float)) { return "float"; }
        if (t == typeof(short)) { return "short"; }
        if (t == typeof(byte)) { return "byte"; }
        if (t == typeof(sbyte)) { return "sbyte"; }
        if (t == typeof(ushort)) { return "ushort"; }
        if (t == typeof(uint)) { return "uint"; }
        if (t == typeof(ulong)) { return "ulong"; }
        if (t == typeof(decimal)) { return "decimal"; }
        return null;
    }

    // Interfaces du framework que les bouchons implémentent aussi (tri, égalité, comparateurs).
    static string Garde(Type d) {
        if (d == typeof(IComparable)) { return "IComparable"; }
        if (d == typeof(IComparable<>)) { return "IComparable"; }
        if (d == typeof(IEquatable<>)) { return "IEquatable"; }
        if (d == typeof(IDisposable)) { return "IDisposable"; }
        if (d == typeof(ICloneable)) { return "ICloneable"; }
        if (d == typeof(global::System.Collections.IComparer)) { return "IComparer"; }
        if (d == typeof(global::System.Collections.Generic.IComparer<>)) { return "IComparer"; }
        if (d == typeof(global::System.Collections.Generic.IEqualityComparer<>)) { return "IEqualityComparer"; }
        return null;
    }

    static Type GardeType(string nom, int arite) {
        switch (nom + arite) {
            case "IComparable0": return typeof(IComparable);
            case "IComparable1": return typeof(IComparable<>);
            case "IEquatable1": return typeof(IEquatable<>);
            case "IDisposable0": return typeof(IDisposable);
            case "ICloneable0": return typeof(ICloneable);
            case "IComparer0": return typeof(global::System.Collections.IComparer);
            case "IComparer1": return typeof(global::System.Collections.Generic.IComparer<>);
            case "IEqualityComparer1": return typeof(global::System.Collections.Generic.IEqualityComparer<>);
        }
        throw new MooditAbsent("type " + nom);
    }

    // Référence de type de l'inventaire : primitif, `!n` (paramètre du type), `!!n` (de la
    // méthode), `@jeton[args]` (type soumis), `#Nom[args]` (interface gardée), `?T`, `x`.
    static string Ref(Type t) {
        if (t.IsByRef || t.IsPointer || t.IsArray) { return "x"; }
        if (t.IsGenericParameter) {
            return (t.DeclaringMethod != null ? "!!" : "!") + t.GenericParameterPosition;
        }
        if (t == typeof(void)) { return "void"; }
        string p = Prim(t);
        if (p != null) { return p; }
        if (t == typeof(object)) { return "object"; }
        Type d = t.IsGenericType ? t.GetGenericTypeDefinition() : t;
        if (d == typeof(Nullable<>)) {
            string a = Ref(t.GetGenericArguments()[0]);
            return a == "x" ? "x" : "?" + a;
        }
        string tete;
        if (Soumis(d)) {
            tete = "@" + d.MetadataToken;
        } else {
            string g = Garde(d);
            if (g == null) { return "x"; }
            tete = "#" + g;
        }
        if (!t.IsGenericType) { return tete; }
        var parts = new List<string>();
        foreach (Type a in t.GetGenericArguments()) {
            string r = Ref(a);
            if (r == "x") { return "x"; }
            parts.Add(r);
        }
        return tete + "[" + string.Join(",", parts.ToArray()) + "]";
    }

    // Jeton d'un type CONCRET (à l'exécution), ou null s'il ne s'écrit pas sur le fil.
    static string Jeton(Type t) {
        if (t.IsGenericParameter || t.ContainsGenericParameters) { return null; }
        string r = Ref(t);
        return r == "x" ? null : r;
    }

    // Type désigné par un jeton reçu du noteur.
    static Type Ty(string s, ref int i) {
        if (s[i] == '?') { i++; return typeof(Nullable<>).MakeGenericType(Ty(s, ref i)); }
        int debut = i;
        while (i < s.Length && s[i] != '[' && s[i] != ',' && s[i] != ']') { i++; }
        string tete = s.Substring(debut, i - debut);
        var args = new List<Type>();
        if (i < s.Length && s[i] == '[') {
            i++;
            while (true) {
                args.Add(Ty(s, ref i));
                if (s[i] == ',') { i++; continue; }
                i++;    // ']'
                break;
            }
        }
        Type t;
        if (tete.StartsWith("@")) {
            t = MODULE.ResolveType(int.Parse(tete.Substring(1), INV));
            if (!Soumis(t)) { throw new MooditAbsent("type " + tete); }
        } else if (tete.StartsWith("#")) {
            t = GardeType(tete.Substring(1), args.Count);
        } else {
            switch (tete) {
                case "int": return typeof(int);
                case "long": return typeof(long);
                case "double": return typeof(double);
                case "bool": return typeof(bool);
                case "string": return typeof(string);
                case "char": return typeof(char);
                case "float": return typeof(float);
                case "short": return typeof(short);
                case "byte": return typeof(byte);
                case "sbyte": return typeof(sbyte);
                case "ushort": return typeof(ushort);
                case "uint": return typeof(uint);
                case "ulong": return typeof(ulong);
                case "decimal": return typeof(decimal);
                case "object": return typeof(object);
            }
            throw new MooditAbsent("type " + tete);
        }
        return args.Count == 0 ? t : t.MakeGenericType(args.ToArray());
    }

    static Type Ty(string s) {
        int i = 0;
        return Ty(s, ref i);
    }

    static int Enregistre(object o) {
        int h;
        if (POIGNEES.TryGetValue(o, out h)) { return h; }
        h = OBJETS.Count;
        OBJETS.Add(o);
        POIGNEES[o] = h;
        return h;
    }

    // Valeur → jeton du fil, d'après son type À L'EXÉCUTION (`declare` : à défaut, pour l'objet
    // d'un type que le noteur ne connaît pas).
    static string Encode(object v, Type declare) {
        if (v == null) { return "N"; }
        Type t = v.GetType();
        if (t == typeof(string)) { return Hexe((string) v); }
        if (t == typeof(int)) { return "i" + ((int) v).ToString(INV); }
        if (t == typeof(long)) { return "l" + ((long) v).ToString(INV); }
        if (t == typeof(double)) { return "d" + ((double) v).ToString("G17", INV); }
        if (t == typeof(float)) { return "f" + ((float) v).ToString("G9", INV); }
        if (t == typeof(bool)) { return (bool) v ? "b1" : "b0"; }
        if (t == typeof(char)) { return "c" + ((int) (char) v).ToString(INV); }
        if (t == typeof(short)) { return "s" + ((short) v).ToString(INV); }
        if (t == typeof(byte)) { return "y" + ((byte) v).ToString(INV); }
        if (t == typeof(sbyte)) { return "Y" + ((sbyte) v).ToString(INV); }
        if (t == typeof(ushort)) { return "w" + ((ushort) v).ToString(INV); }
        if (t == typeof(uint)) { return "u" + ((uint) v).ToString(INV); }
        if (t == typeof(ulong)) { return "U" + ((ulong) v).ToString(INV); }
        if (t == typeof(decimal)) { return "m" + ((decimal) v).ToString(INV); }
        string jt = Soumis(t) ? Jeton(t) : null;
        if (t.IsEnum && jt != null) {
            return "e" + jt + ":" + Convert.ToInt64(v, INV).ToString(INV);
        }
        if (t.IsValueType && jt != null) { return "v" + jt + ":" + Etat(v); }
        int h = Enregistre(v);
        // Type le plus proche que le noteur a en bouchon : la classe elle-même, ou sa mère.
        for (Type c = t; c != null; c = c.BaseType) {
            string j = Soumis(c) ? Jeton(c) : null;
            if (j != null) { return "o" + h + ":" + j; }
        }
        string jd = declare == null ? null : Jeton(declare);
        return "o" + h + (jd != null && jd != "object" ? ":" + jd : "");
    }

    static object Decode(string jeton, Type cible) {
        if (cible.IsByRef) { cible = cible.GetElementType(); }
        Type sous = Nullable.GetUnderlyingType(cible);
        if (sous != null) { cible = sous; }
        if (jeton == "N") { return null; }
        char tag = jeton[0];
        string r = jeton.Substring(1);
        object v;
        switch (tag) {
            case 'H': return Texte(r);
            case 'i': v = int.Parse(r, INV); break;
            case 'l': v = long.Parse(r, INV); break;
            case 'd': v = double.Parse(r, INV); break;
            case 'f': v = float.Parse(r, INV); break;
            case 'b': v = r == "1"; break;
            case 'c': v = (char) int.Parse(r, INV); break;
            case 's': v = short.Parse(r, INV); break;
            case 'y': v = byte.Parse(r, INV); break;
            case 'Y': v = sbyte.Parse(r, INV); break;
            case 'w': v = ushort.Parse(r, INV); break;
            case 'u': v = uint.Parse(r, INV); break;
            case 'U': v = ulong.Parse(r, INV); break;
            case 'm': v = decimal.Parse(r, INV); break;
            case 'o': {
                int deux = r.IndexOf(':');
                int h = int.Parse(deux < 0 ? r : r.Substring(0, deux), INV);
                if (h < 0 || h >= OBJETS.Count) { throw new MooditAbsent("poignee"); }
                return OBJETS[h];
            }
            case 'v': {
                int deux = r.IndexOf(':');
                return Restaure(Ty(r.Substring(0, deux)), r.Substring(deux + 1));
            }
            case 'e': {
                int deux = r.IndexOf(':');
                return Enum.ToObject(Ty(r.Substring(0, deux)), long.Parse(r.Substring(deux + 1), INV));
            }
            default: throw new MooditAbsent("valeur");
        }
        // Primitif reçu pour un autre primitif (`long` attendu, `int` littéral) : conversion.
        if (cible != typeof(object) && cible != v.GetType() && !cible.IsInterface
                && (cible.IsPrimitive || cible == typeof(decimal))) {
            return Convert.ChangeType(v, cible, INV);
        }
        return v;
    }

    // ÉTAT d'une structure du code soumis : ses champs, dans l'ordre de déclaration. Un champ
    // de type référence voyage par poignée (une copie de la structure partage l'objet, comme
    // en C#) ; tout s'écrit en hexadécimal, opaque pour le noteur.
    static FieldInfo[] Champs(Type t) {
        FieldInfo[] champs = t.GetFields(CHAMPS);
        Array.Sort(champs, (a, b) => a.MetadataToken.CompareTo(b.MetadataToken));
        return champs;
    }

    static string Etat(object boite) {
        var parts = new List<string>();
        foreach (FieldInfo f in Champs(boite.GetType())) {
            parts.Add(Encode(f.GetValue(boite), f.FieldType));
        }
        return EnHex(string.Join(";", parts.ToArray()));
    }

    static object Restaure(Type t, string hex) {
        object boite = Activator.CreateInstance(t);
        if (hex.Length == 0) { return boite; }      // default(T) du noteur : mise à zéro
        string[] parts = Texte(hex).Split(';');
        FieldInfo[] champs = Champs(t);
        if (parts.Length != champs.Length) { throw new MooditAbsent("etat"); }
        for (int i = 0; i < champs.Length; i++) {
            champs[i].SetValue(boite, Decode(parts[i], champs[i].FieldType));
        }
        return boite;
    }

    // Membre désigné par son jeton de métadonnées, parmi ceux que DÉCLARE le type (construit,
    // pour un générique) : rien d'autre n'est atteignable, ni le serveur ni le framework.
    static MemberInfo Membre(string jt, string jm) {
        Type decl = Ty(jt);
        int jeton = int.Parse(jm, INV);
        if (!Soumis(decl)) { throw new MooditAbsent(jm); }
        foreach (MemberInfo m in decl.GetMembers(DECLARES)) {
            if (m.MetadataToken == jeton && (m is MethodBase || m is FieldInfo)) { return m; }
        }
        throw new MooditAbsent(jm);
    }

    static object[] Arguments(ParameterInfo[] attendus, string[] parts, int depart) {
        object[] donnes = new object[attendus.Length];
        int fournis = parts.Length - depart;
        for (int i = 0; i < attendus.Length; i++) {
            // Paramètre optionnel omis : sa valeur par défaut, celle du code soumis.
            donnes[i] = i >= fournis ? attendus[i].DefaultValue
                    : Decode(parts[i + depart], attendus[i].ParameterType);
        }
        return donnes;
    }

    // Requête : id|verbe|… ; réponse : id|ok|valeur|état de `this` (structure) ou « - ».
    static string Traite(string[] p) {
        string verbe = p[1];
        if (verbe == "new") {
            Type decl = Ty(p[2]);
            object o;
            if (p[3] == "-") {
                o = Activator.CreateInstance(decl);     // structure : constructeur implicite
            } else {
                var c = (ConstructorInfo) Membre(p[2], p[3]);
                o = c.Invoke(Arguments(c.GetParameters(), p, 4));
            }
            return "ok|" + Encode(o, decl) + "|-";
        }
        if (verbe == "bcl") {
            // Méthode d'une interface GARDÉE du framework (CompareTo, Equals, Compare…).
            object soi = Decode(p[4], typeof(object));
            Type it = Ty(p[2]);
            MethodInfo mi = null;
            foreach (MethodInfo c in it.GetMethods()) {
                if (c.Name == p[3] && c.GetParameters().Length == p.Length - 5) { mi = c; break; }
            }
            if (mi == null) { throw new MooditAbsent(p[3]); }
            object r = mi.Invoke(soi, Arguments(mi.GetParameters(), p, 5));
            return "ok|" + Encode(r, mi.ReturnType) + "|" + (soi != null && soi.GetType().IsValueType && Soumis(soi.GetType()) ? Etat(soi) : "-");
        }
        if (verbe == "eq" || verbe == "hash" || verbe == "str" || verbe == "msg") {
            object soi = Decode(p[2], typeof(object));
            object r = verbe == "eq" ? (object) soi.Equals(Decode(p[3], typeof(object)))
                    : verbe == "hash" ? (object) soi.GetHashCode()
                    : verbe == "msg" ? (object) (soi is Exception ? ((Exception) soi).Message : null)
                    : soi.ToString();
            return "ok|" + Encode(r, typeof(object)) + "|-";
        }
        MemberInfo m = Membre(p[2], p[3]);
        object cible = p[5] == "-" ? null : Decode(p[5], typeof(object));
        object valeur;
        if (verbe == "get") {
            valeur = ((FieldInfo) m).GetValue(cible);
            return "ok|" + Encode(valeur, ((FieldInfo) m).FieldType) + "|" + EtatDe(cible);
        }
        if (verbe == "set") {
            var f = (FieldInfo) m;
            f.SetValue(cible, Decode(p[6], f.FieldType));
            return "ok|N|" + EtatDe(cible);
        }
        var mb = (MethodInfo) m;
        if (p[4] != "-") {
            var margs = new List<Type>();
            foreach (string a in p[4].Split('~')) { margs.Add(Ty(a)); }
            mb = mb.MakeGenericMethod(margs.ToArray());
        }
        valeur = mb.Invoke(cible, Arguments(mb.GetParameters(), p, 6));
        return "ok|" + Encode(valeur, mb.ReturnType) + "|" + EtatDe(cible);
    }

    static string EtatDe(object cible) {
        return cible != null && cible.GetType().IsValueType && Soumis(cible.GetType()) ? Etat(cible) : "-";
    }

    public static int Main(string[] args) {
        if (args.Length > 0 && args[0] == "--api") {
            Inventaire();
            return 0;
        }
        string ligne;
        while ((ligne = Console.In.ReadLine()) != null) {
            string[] parts = ligne.Split('|');
            if (parts.Length < 2) { continue; }
            string reponse;
            try {
                reponse = parts[0] + "|" + Traite(parts);
            } catch (Exception e) {
                Exception cause = e is TargetInvocationException && e.InnerException != null ? e.InnerException : e;
                if (cause is MooditAbsent) {
                    // Membre ABSENT : ni une erreur du code soumis ni une note.
                    reponse = parts[0] + "|absent|" + cause.Message.Replace('|', ' ');
                } else {
                    // Type de l'exception (le noteur relance la même, que le harnais peut
                    // attraper) : jeton du type soumis, et sa base de la bibliothèque.
                    Type ct = cause.GetType();
                    string objet = "-";
                    if (Soumis(ct)) {
                        try { objet = Encode(cause, typeof(object)); } catch (Exception) { }
                    }
                    reponse = parts[0] + "|err|" + BaseBcl(ct).FullName + "," + objet.Replace('|', ' ')
                            + "|" + (cause.Message ?? "").Replace('|', ' ');
                }
            }
            // Une ligne ENTIÈRE : le message d'une exception du code soumis peut porter des sauts
            // de ligne.
            string ligneReponse = reponse.Replace('\n', ' ').Replace('\r', ' ');
            Console.Out.Write("\n" + ligneReponse + "\n");
            Console.Out.Flush();
        }
        return 0;
    }

    // ───────────── Inventaire (--api) ─────────────
    // Lu sur les MÉTADONNÉES de l'assemblage, sans exécuter le code soumis (aucun constructeur
    // statique, aucune valeur de champ, aucun attribut instancié). Une ligne par élément, champs
    // séparés par des tabulations ; le superviseur valide chaque nom.
    static string Params(ParameterInfo[] ps) {
        var parts = new List<string>();
        foreach (ParameterInfo pi in ps) {
            Type pt = pi.ParameterType;
            string r;
            if (pt.IsByRef) {
                // `in` (lecture seule) se passe comme une valeur ; `ref`/`out` non.
                r = pi.IsIn && !pi.IsOut ? Ref(pt.GetElementType()) : "x";
            } else {
                r = Ref(pt);
            }
            if (pi.IsDefined(typeof(ParamArrayAttribute), false)) { r = "x"; }
            parts.Add(r + (pi.IsOptional ? "=" : ""));
        }
        return string.Join(" ", parts.ToArray());
    }

    static string GParams(Type[] gs) {
        var parts = new List<string>();
        foreach (Type g in gs) {
            var a = g.GenericParameterAttributes;
            string f = "";
            if ((a & GenericParameterAttributes.Covariant) != 0) { f += "+"; }
            if ((a & GenericParameterAttributes.Contravariant) != 0) { f += "-"; }
            if ((a & GenericParameterAttributes.ReferenceTypeConstraint) != 0) { f += "c"; }
            if ((a & GenericParameterAttributes.NotNullableValueTypeConstraint) != 0) { f += "s"; }
            if ((a & GenericParameterAttributes.DefaultConstructorConstraint) != 0
                    && (a & GenericParameterAttributes.NotNullableValueTypeConstraint) == 0) { f += "n"; }
            parts.Add(g.Name + ":" + f);
        }
        return string.Join(" ", parts.ToArray());
    }

    static string Surcharge(MethodInfo m) {
        // Redéfinition : la méthode de base en a déjà le bouchon (ou MooditObjet, pour object).
        MethodInfo b = m.GetBaseDefinition();
        if (b == null || b.DeclaringType == m.DeclaringType) { return "-"; }
        return Soumis(b.DeclaringType) ? "@" : "B";
    }

    static void Inventaire() {
        var sortie = new StringBuilder();
        Type[] types;
        try {
            types = MODULE.GetTypes();
        } catch (ReflectionTypeLoadException e) {
            types = e.Types;
        }
        foreach (Type t in types) {
            if (t == null || !Soumis(t)) { continue; }
            int jt = t.MetadataToken;
            string genre = t.IsEnum ? "enum" : t.IsInterface ? "interface" : t.IsValueType ? "struct" : "class";
            string drapeaux = (t.IsAbstract ? "a" : "") + (t.IsSealed ? "s" : "")
                    + (t.IsEnum && t.IsDefined(typeof(FlagsAttribute), false) ? "f" : "");
            string nom = t.Name;
            int tick = nom.IndexOf('`');
            if (tick >= 0) { nom = nom.Substring(0, tick); }
            string mere = genre == "class" && t.BaseType != null && t.BaseType != typeof(object) ? Ref(t.BaseType) : "-";
            var interfaces = new List<string>();
            if (!t.IsEnum) {
                foreach (Type i in t.GetInterfaces()) {
                    string r = Ref(i);
                    if (r != "x") { interfaces.Add(r); }
                }
            }
            sortie.Append("T\t" + jt + "\t" + genre + "\t" + drapeaux + "\t" + (t.DeclaringType == null ? (t.Namespace ?? "") : "")
                    + "\t" + nom + "\t" + (t.DeclaringType != null ? t.DeclaringType.MetadataToken.ToString(INV) : "-")
                    + "\t" + GParams(t.GetGenericArguments()) + "\t" + mere + "\t" + string.Join(" ", interfaces.ToArray())
                    + "\t" + (t.IsEnum ? Ref(Enum.GetUnderlyingType(t)) : "-")
                    + "\t" + (genre == "class" && typeof(Exception).IsAssignableFrom(t) ? BaseBcl(t).FullName : "-")
                    + "\n");
            if (t.IsEnum) {
                foreach (FieldInfo f in t.GetFields(BindingFlags.Public | BindingFlags.Static)) {
                    object brut = f.GetRawConstantValue();
                    sortie.Append("E\t" + jt + "\t" + f.Name + "\t" + Convert.ToString(brut, INV) + "\n");
                }
                continue;
            }
            foreach (ConstructorInfo c in t.GetConstructors(DECLARES)) {
                if (c.IsStatic) { continue; }
                sortie.Append("C\t" + jt + "\t" + c.MetadataToken + "\t" + Params(c.GetParameters()) + "\n");
            }
            foreach (MethodInfo m in t.GetMethods(DECLARES)) {
                bool op = m.IsSpecialName && m.Name.StartsWith("op_");
                if (m.IsSpecialName && !op) { continue; }   // accesseurs : lignes P
                if (m.Name.IndexOf('.') >= 0 || m.Name.IndexOf('<') >= 0) { continue; }   // implémentation explicite, engendrée
                string f = (m.IsStatic ? "s" : "") + (m.IsPrivate ? "p" : "") + (m.IsAbstract ? "a" : "") + (op ? "O" : "")
                        + (m.IsDefined(typeof(global::System.Runtime.CompilerServices.ExtensionAttribute), false) ? "x" : "");
                sortie.Append("M\t" + jt + "\t" + m.MetadataToken + "\t" + f + "\t" + m.Name + "\t"
                        + GParams(m.GetGenericArguments()) + "\t" + Ref(m.ReturnType) + "\t" + Params(m.GetParameters())
                        + "\t" + Surcharge(m) + "\n");
            }
            foreach (PropertyInfo pr in t.GetProperties(DECLARES)) {
                if (pr.Name.IndexOf('.') >= 0) { continue; }
                MethodInfo g = pr.GetGetMethod(true), s = pr.GetSetMethod(true);
                MethodInfo un = g ?? s;
                string f = (un.IsStatic ? "s" : "") + (un.IsAbstract ? "a" : "");
                sortie.Append("P\t" + jt + "\t" + pr.Name + "\t" + f + "\t" + Ref(pr.PropertyType)
                        + "\t" + (g != null ? g.MetadataToken.ToString(INV) : "-")
                        + "\t" + (s != null ? s.MetadataToken.ToString(INV) : "-")
                        + "\t" + Params(pr.GetIndexParameters()) + "\t" + Surcharge(un) + "\n");
            }
            foreach (FieldInfo f in t.GetFields(DECLARES)) {
                if (f.Name.IndexOf('<') >= 0 || f.IsSpecialName) { continue; }
                string d = (f.IsStatic ? "s" : "") + (f.IsInitOnly || f.IsLiteral ? "r" : "");
                sortie.Append("F\t" + jt + "\t" + f.MetadataToken + "\t" + d + "\t" + f.Name + "\t" + Ref(f.FieldType) + "\n");
            }
        }
        Console.Out.Write("\n" + sortie.ToString() + "\n");
        Console.Out.Flush();
    }
}

}
"""


def cs_server_source():
    """Serveur RPC C# (cf. CS_SERVER_SOURCE). PURE (testée)."""
    return CS_SERVER_SOURCE


def _digit_separator(src_text, i, token_start):
    """L'apostrophe en `i` est-elle un séparateur de chiffres (`1'000`, `0xFF'FF`) ? PURE.

    Oui si elle suit un jeton NUMÉRIQUE (qui commence par un chiffre) et précède un chiffre
    hexadécimal. Les préfixes de caractère (`L'a'`, `u'a'`, `u8'a'`) commencent par une lettre,
    et `x = 'a'` n'a pas de jeton collé devant : ils restent des littéraux.

    `token_start` est le début du jeton collé devant l'apostrophe (None s'il n'y en a pas),
    tenu à jour par le balayage de blank_code. Le retrouver en remontant le texte à chaque
    apostrophe était quadratique : 100 Ko de `1'a'a'a…` prenaient quatre minutes par cas."""
    if i + 1 >= len(src_text) or src_text[i + 1] not in "0123456789abcdefABCDEF":
        return False
    return token_start is not None and src_text[token_start].isdigit()


def blank_code(src_text, backticks=False, rust=False):
    """Source sans commentaires ni litteraux, pour l EXTRACTION seulement (lignes preservees).

    Une fonction gardee en commentaire de bloc etait extraite comme une vraie signature :
    bouchon en double, echec de compilation, 0 sur une reponse juste. Porte du correctif C#
    aux quatre autres langages. `backticks` couvre les chaines brutes Go ; `rust` masque
    d abord les litteraux de caractere via CHAR_LITERAL (une apostrophe de lifetime n ouvre
    pas une chaine) et gere les chaines brutes r"..."/r#"..."#."""
    src_text = src_text or ""
    if rust:
        src_text = CHAR_LITERAL.sub(lambda m: " " * len(m.group(0)), src_text)
    res = []
    i = 0
    n = len(src_text)
    token_start = None       # début du jeton (lettres, chiffres, `_`, séparateurs) en cours
    while i < n:
        c = src_text[i]
        two_chars = src_text[i:i + 2]
        # Le jeton ne survit qu'aux deux branches qui le prolongent (séparateur, caractère de
        # mot) : toute autre le coupe.
        token, token_start = token_start, None
        if two_chars == "//":
            while i < n and src_text[i] != chr(10):
                res.append(" ")
                i += 1
        elif two_chars == "/*":
            res.append("  ")
            i += 2
            depth = 1
            while i < n and depth:
                if rust and src_text[i:i + 2] == "/*":
                    depth += 1
                    res.append("  ")
                    i += 2
                elif src_text[i:i + 2] == "*/":
                    depth -= 1
                    res.append("  ")
                    i += 2
                else:
                    res.append(src_text[i] if src_text[i] == chr(10) else " ")
                    i += 1
        elif rust and c == "r" and src_text[i + 1:i + 2] in ('"', "#"):
            j = i + 1
            hashes = 0
            while src_text[j:j + 1] == "#":
                hashes += 1
                j += 1
            if src_text[j:j + 1] != '"':
                res.append(c)
                i += 1
                continue
            finish = '"' + "#" * hashes
            k = src_text.find(finish, j + 1)
            k = n if k < 0 else k + len(finish)
            for x in src_text[i:k]:
                res.append(x if x == chr(10) else " ")
            i = k
        elif backticks and c == "`":
            res.append(" ")
            i += 1
            while i < n and src_text[i] != "`":
                res.append(src_text[i] if src_text[i] == chr(10) else " ")
                i += 1
            if i < n:
                res.append(" ")
                i += 1
        elif not rust and c in "RuUL" and cpp_raw_string_end(src_text, i) is not None:
            # Chaîne BRUTE C++ (`R"(…)"`, `R"délim(…)délim"`, préfixes `u8R`, `uR`, `UR`, `LR`) :
            # un guillemet qu'elle contient (`R"(")"`) ouvrait une chaîne ordinaire jamais
            # fermée, la suite était blanchie, et les fonctions suivantes disparaissaient de
            # l'extraction — une réponse juste notée 0 au mauvais motif.
            k = cpp_raw_string_end(src_text, i)
            for x in src_text[i:k]:
                res.append(x if x == chr(10) else " ")
            i = k
        elif not rust and c == chr(39) and _digit_separator(src_text, i, token):
            # Séparateur de chiffres C++14 (`1'000`) : pas un littéral. Le prendre pour une
            # ouverture blanchissait la suite jusqu'à la prochaine apostrophe, et les fonctions
            # suivantes disparaissaient de l'extraction (« aucune fonction exploitable »).
            token_start = token
            res.append(c)
            i += 1
        elif c == '"' or (not rust and c == chr(39)):
            quote = c
            res.append(" ")
            i += 1
            # Un littéral de caractère ne passe pas la fin de ligne : l'apostrophe d'une
            # directive (`#error l'entrée…`, `#pragma message`) blanchissait sinon tout le
            # fichier jusqu'à l'apostrophe suivante, et les fonctions disparaissaient de
            # l'extraction (« aucune fonction exploitable » sur une réponse juste).
            while i < n and src_text[i] != quote and not (quote == chr(39) and src_text[i] == chr(10)):
                if src_text[i] == chr(92) and i + 1 < n and src_text[i + 1] != chr(10):
                    res.append("  ")
                    i += 2
                else:
                    res.append(src_text[i] if src_text[i] == chr(10) else " ")
                    i += 1
            if i < n and src_text[i] == quote:
                res.append(" ")
                i += 1
        else:
            if c.isalnum() or c == "_":
                token_start = i if token is None else token
            res.append(c)
            i += 1
    return "".join(res)


def cs_strip_comments(src_text):
    """Source C# sans commentaires ni litteraux (remplaces par des espaces, lignes preservees).

    Un `class X` dans un commentaire ou une chaine leurrait le choix de la classe principale et
    la liste des `typeof` du serveur : un etudiant qui gardait une ancienne version en
    commentaire voyait sa soumission correcte echouer sur un type qu'il n'a pas ecrit. PURE
    (testee). Verbatim `@"..."` (ou `""` echappe un guillemet et `\\` est litteral) et
    interpolees `$"..."` comprises."""
    res = []
    i = 0
    n = len(src_text or "")
    src_text = src_text or ""
    # Rien que des blancs depuis le début de la ligne (dans le texte ORIGINAL), tenu à jour
    # morceau par morceau : relire la ligne à chaque `#` était quadratique — 3 s par cas pour
    # `a` suivi de 99 999 `#`, dans le superviseur et hors de tout délai.
    line_blank = True
    while i < n:
        start = i
        two_chars = src_text[i:i + 2]
        # Une directive (`#region Méthodes d'aide`, `#if`, `#pragma`) va jusqu'à la fin de sa
        # ligne et ne porte aucun littéral : son apostrophe ouvrait un littéral de caractère
        # jamais fermé, tout le reste du fichier était blanchi, et une réponse juste rendait
        # « Aucune méthode exploitable ».
        directive = src_text[i] == "#" and line_blank
        if two_chars == "//" or directive:
            while i < n and src_text[i] != chr(10):
                res.append(" ")
                i += 1
        elif two_chars == "/*":
            res.append("  ")
            i += 2
            while i < n and src_text[i:i + 2] != "*/":
                res.append(src_text[i] if src_text[i] == chr(10) else " ")
                i += 1
            if i < n:
                res.append("  ")
                i += 2
        elif two_chars == '@"' or src_text[i:i + 3] in ('$@"', '@$"'):
            newline = 3 if src_text[i:i + 3] in ('$@"', '@$"') else 2
            res.append(" " * newline)
            i += newline
            while i < n:
                if src_text[i] == '"':
                    if src_text[i + 1:i + 2] == '"':
                        res.append("  ")
                        i += 2
                        continue
                    res.append(" ")
                    i += 1
                    break
                res.append(src_text[i] if src_text[i] == chr(10) else " ")
                i += 1
        elif src_text[i] in ('"', chr(39)):
            quote = src_text[i]
            res.append(" ")
            i += 1
            while i < n and src_text[i] != quote:
                if src_text[i] == chr(92) and i + 1 < n:
                    res.append("  ")
                    i += 2
                else:
                    res.append(src_text[i] if src_text[i] == chr(10) else " ")
                    i += 1
            if i < n:
                res.append(" ")
                i += 1
        else:
            res.append(src_text[i])
            i += 1
        consumed = src_text[start:i]
        cut = consumed.rfind(chr(10))
        if cut >= 0:
            line_blank = not consumed[cut + 1:].strip()
        else:
            line_blank = line_blank and not consumed.strip()
    return "".join(res)


CS_NAMESPACE_SCAN = re.compile(r"\bnamespace\s+([\w.]+)\s*([{;])|[{}]")


def cs_namespaces(source):
    """Espaces de noms declares (bloc ou fichier), QUALIFIÉS : le serveur les importe. PURE
    (testee).

    Qualifiés par leur imbrication : `namespace Cours { namespace Quiz { … } }` déclare
    `Cours` et `Cours.Quiz`. Le nom seul donnait `using Quiz;`, introuvable (CS0246) : le
    serveur ne compilait plus, et une réponse juste était notée 0 sur une erreur dans un
    fichier que l'étudiant n'a pas écrit (revue #246). Un seul balayage des accolades, une
    pile des préfixes : coût linéaire."""
    names, stack, file_scope = {}, [], ""
    for m in CS_NAMESPACE_SCAN.finditer(source or ""):
        current = stack[-1] if stack else file_scope
        if m.group(1):
            qualified = current + "." + m.group(1) if current else m.group(1)
            # Dans l'ordre, sans doublon, par dictionnaire (et non `not in` sur une liste).
            names[qualified] = None
            if m.group(2) == "{":
                stack.append(qualified)
            else:
                file_scope = qualified      # `namespace X;` : vaut pour tout le fichier
        elif m.group(0) == "{":
            stack.append(current)
        elif stack:
            stack.pop()
    return list(names)


def grader_uid():
    """UID du NOTEUR : distinct de celui de l'étudiant, sans entrée dans /etc/passwd (setuid
    prend un numéro). C'est cette séparation qui rend /proc/<pid>/mem du noteur inaccessible au
    code noté, quelles que soient les règles de ptrace de l'hôte."""
    return STUDENT_UID + 1


def demote_grader():
    """preexec_fn du processus NOTEUR des compilés : son propre UID, son propre groupe de
    processus. Victime de l'OOM APRÈS le code soumis (OOM_ADJ_TRUSTED), jamais intuable : le
    -1000 hérité du superviseur aurait bloqué l'OOM du cgroup.

    SIGXFSZ est IGNORÉ (ignore_file_size_signal) : Popen (restore_signals=True) le remet à
    SIG_DFL avant ce preexec, et un noteur C/C++/Rust dont le harnais écrivait au-delà de
    FSIZE_LIMIT sur `grader.err` était TUÉ (mesuré : -25 dans moodit-runner-c et -rust) — cas
    classé « tué par signal », jamais « grader.err au plafond » (note_grader_output_lost),
    atteint seulement en Java/Go. Ignoré, le signal laisse l'écriture échouer en EFBIG : le
    noteur sort sans jeton — en 0 si le harnais ignore l'erreur (C), en 1 si elle le fait
    échouer (`eprintln!` panique en Rust, IOException en C#) — et le plafond est reconnu à
    toute sortie (note_grader_output_lost). SIG_IGN survit à exec.
    L'étudiant (demote_student) n'est pas touché : il garde SIG_DFL, comme avant."""
    mark_oom_victim(OOM_ADJ_TRUSTED)
    os.setsid()
    os.setgroups([])
    os.setgid(grader_uid())
    os.setuid(grader_uid())
    resource.setrlimit(resource.RLIMIT_FSIZE, (FSIZE_LIMIT, FSIZE_LIMIT))
    resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))
    ignore_file_size_signal()


def ignore_file_size_signal():
    """SIGXFSZ ignoré (cf. demote_grader). Sans SIGXFSZ (tests hors Linux), rien à faire."""
    sigxfsz = getattr(signal, "SIGXFSZ", None)
    if sigxfsz is not None:
        signal.signal(sigxfsz, signal.SIG_IGN)


def run_pair(grader_cmd, student_cmd, cwd, g_env, s_env, timeout_s, g_err_path, s_err_path):
    """Lance le NOTEUR et le processus ÉTUDIANT avec des tubes CROISÉS et des UID distincts.

    → (code du noteur, expiré, stderr du noteur, stderr de l'étudiant).

    stdout/stdin du noteur sont le tube vers l'étudiant ; son stderr — où atterrit le nonce —
    n'est tenu par personne d'autre que root. Le noteur PILOTE : quand il a fini, l'étudiant n'a
    plus de raison de vivre, et c'est son EOF qui l'arrête (ou un kill, s'il s'accroche)."""
    req_r, req_w = os.pipe()        # noteur → étudiant
    rep_r, rep_w = os.pipe()        # étudiant → noteur
    g_err = s_err = None
    procs = []
    try:
        g_err, s_err = open_output(g_err_path), open_output(s_err_path)
        grader_proc = subprocess.Popen(grader_cmd, cwd=cwd, env=g_env, stdin=rep_r, stdout=req_w,
                                       stderr=g_err, preexec_fn=oom_victim_first(demote_grader))
        procs.append(grader_proc)
        student_side = subprocess.Popen(student_cmd, cwd=cwd, env=s_env, stdin=req_r, stdout=rep_w,
                                    stderr=s_err, preexec_fn=oom_victim_first(demote_student))
        procs.append(student_side)
        for fd in (req_r, req_w, rep_r, rep_w):
            os.close(fd)            # le parent lâche les quatre extrémités : EOF se propage
        expired = False
        try:
            code = grader_proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            code, expired = None, True
        for proc in procs:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                proc.wait(timeout=PUMP_SWEEP_JOIN_S)
            except subprocess.TimeoutExpired:
                pass
        kill_student_survivors()
        purge_shared_dirs()
        return code, expired, read_capped(g_err_path), read_capped(s_err_path)
    except OSError as e:
        for fd in (req_r, req_w, rep_r, rep_w):
            try:
                os.close(fd)
            except OSError:
                pass
        # Le noteur peut être DÉJÀ lancé quand le lancement de l'étudiant échoue : sans ceci, un
        # harnais qui boucle sans appeler de bouchon restait vivant, non récolté, jusqu'à la fin
        # du conteneur.
        for proc in procs:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                proc.wait(timeout=PUMP_SWEEP_JOIN_S)
            except subprocess.TimeoutExpired:
                pass
        # `grader.err` est sur le tmpfs du NOTEUR : son ouverture en ENOSPC est une panne de
        # plateforme (grader_fs_full) ; celle de `student.err` (/box), une perte imputable.
        if grader_fs_full(e):
            note_grader_fs_full(EXIT_STATE, "ouverture de grader.err impossible : %r" % e)
        else:
            EXIT_STATE.lost = True
            event("espace_sature", case=EXIT_STATE.case,
                  detail="lancement du couple impossible : %r" % e)
        return None, False, "", ""
    finally:
        for stream, stream_path in ((g_err, g_err_path), (s_err, s_err_path)):
            if stream is not None:
                try:
                    stream.close()
                except OSError as e:
                    if grader_fs_full(e, stream_path):
                        note_grader_fs_full(EXIT_STATE, "fermeture de grader.err impossible")
                    else:
                        EXIT_STATE.lost = True


# Classes produites par la compilation du code soumis, au plus (fichiers .class, imbriquées et
# anonymes comprises) : la même borne que l'artefact gardé d'un cas à l'autre. Au-delà, javap
# (LIST_TIMEOUT_S, 5 s) et le javac du serveur RPC, qui les lisent toutes, pouvaient être
# poussés au délai PAR LE CODE SOUMIS — or leur expiration est « interrompue » (cf.
# platform_aborted), sans note : 7 611 `class qXXX{}` (99 Ko) faisaient expirer javap à chaque
# cas, canaris compris, et la tentative était rejouée à volonté. Mesuré (1 CPU, 1 Go) : javap
# 1,1 s et javac du serveur 2,1 s pour 256 classes, l'essentiel étant le démarrage de la JVM ;
# une solution honnête en a quelques-unes.
JAVA_MAX_CLASSES = STUDENT_ARTIFACT_MAX_FILES


def javap_aborted_message(klass):
    """Message d'un inventaire javap expiré ou tué : commence par TOOL_ABORTED, pour que le cas
    soit INTERROMPU (cf. platform_aborted) et non noté 0. FONCTION PURE (testée)."""
    return (TOOL_ABORTED + " : l'inventaire des méthodes de la classe " + klass + " (javap) a "
            "dépassé " + str(LIST_TIMEOUT_S) + " s ou a été arrêté (machine de correction "
            "chargée). Le code soumis n'est pas en cause : la correction est à rejouer.")


# Refus d'un `package …;` dans le code soumis Java (cf. run_java_rpc), tel que l'étudiant le lit.
# Le bouton « Exécuter » ne l'accepte pas davantage : il lance `java Solution.java` à plat, et le
# JDK refuse (« end of path to source file does not match its package name »).
JAVA_PACKAGE_REFUSAL = ("Retirez la ligne « package … ; » en tête du fichier : la notation, comme "
                        "le bouton « Exécuter », attend la classe dans le paquet par défaut.")


def java_class_count_refusal(count):
    """Message de refus si la compilation du code soumis a produit plus de JAVA_MAX_CLASSES
    classes, sinon None. FONCTION PURE (testée). Ne dépend que du code soumis : canaris et cas
    réels sont refusés ensemble."""
    if count <= JAVA_MAX_CLASSES:
        return None
    return ("Trop de classes pour la notation : la compilation du code soumis en produit %d "
            "(au plus %d, classes imbriquées et anonymes comprises). Regroupez-les."
            % (count, JAVA_MAX_CLASSES))


def run_java_rpc(case_dir, env, timeout_s, case_index):
    """Notation NON FALSIFIABLE d'un cas Java : harnais booléen, deux processus, deux UID.

    Le code étudiant est compilé SEUL (il ne voit jamais le harnais) ; ses signatures sont lues
    avec javap ; un bouchon de mêmes signatures est compilé AVEC le harnais du prof et le nonce.
    Verdict = le nonce est présent sur le stderr du noteur. L'étudiant ne peut pas le produire :
    il n'est ni dans son processus, ni dans ses fichiers, ni dans sa mémoire."""
    src = os.path.join(case_dir, "src")
    student_src = os.path.join(case_dir, "etu_src")
    student_classes = os.path.join(case_dir, "etu_classes")
    # Côté NOTEUR, tout dans son dossier privé, sur son tmpfs (cf. GRADER_PRIVATE) : not_classes
    # compte une entrée par classe du harnais (anonymes, lambdas), et sa taille — visible dans le
    # cwd du code soumis — distinguait un canari d'un cas réel, comme nc.err ou grader.err ;
    # dans /box, même hors de vue, ses fichiers décalaient les inodes de etu_src/MooditServer.java
    # et de ce qui suit.
    private = grader_private_dir(case_dir)
    grader_src = os.path.join(private, "not_src")
    grader_classes = os.path.join(private, "not_classes")
    for d in (student_src, student_classes, grader_src, grader_classes):
        os.makedirs(d, exist_ok=True)
    # Le dossier du NOTEUR est ferme des sa naissance, et la compilation ETUDIANTE tourne sous
    # l'UID etudiant dans des dossiers a lui — meme regime que les quatre langages a inclusion
    # textuelle, pour un seul invariant au lieu de six.
    os.chmod(grader_src, 0o700)
    os.chmod(grader_classes, 0o700)
    lock_src_dir(case_dir)
    build_area = student_build_dir(case_dir)
    for d in (student_src, student_classes):
        os.chown(d, STUDENT_UID, STUDENT_GID)
        os.chmod(d, 0o700)

    # 1. Le code étudiant, SEUL. Son fichier harnais n'est même pas copié ici.
    student_file = None
    java_sources = []
    for ident in sorted(os.listdir(src)):
        if not ident.endswith(".java") or ident.startswith("Moodit"):
            continue
        with open(os.path.join(src, ident), "r", encoding="utf-8", errors="replace") as f:
            body_text = f.read()
        if "__MOODIT_HARNAIS__" in body_text:
            continue                      # le harnais du prof ne suit JAMAIS l'etudiant
        java_sources.append(body_text)
        student_file = os.path.join(student_src, ident)
        with open(student_file, "w", encoding="utf-8") as f:
            f.write(body_text)
        set_owner_mode(student_file, STUDENT_UID, STUDENT_GID, 0o600)
        student_content = body_text
    if student_file is None:
        return None, "Aucun fichier de code soumis"
    # Un `package ...;` fait compiler la classe dans un SOUS-DOSSIER : la decouverte plate des
    # .class la manquait, javap tournait sans classe, et le cas tombait dans « aucune methode
    # exploitable » — un 0 avec un message qui ne designe pas la cause. On le DIT, au lieu de
    # rethreader le nom qualifie dans tout le pipeline (risque de recreer le defaut qu on ferme).
    # Source BLANCHIE : un `package` en commentaire ou chaine ne declenche rien.
    if PACKAGE_JAVA.search(blank_code(student_content)):
        return None, JAVA_PACKAGE_REFUSAL
    code, expired = compile_student(["javac", "-encoding", "UTF-8", "-d", student_classes, student_file],
                                    case_dir, student_build_env(build_area), case_dir, [student_file],
                                    os.path.join(case_dir, "cc.out"), os.path.join(case_dir, "cc.err"),
                                    student_classes)
    if expired or code != 0:
        return None, "Échec de compilation :\n" + read_capped(os.path.join(case_dir, "cc.err"))[:1500]
    require_box_room()      # la compilation soumise a pu remplir /box (cf. BOX_MIN_FREE_BYTES)

    # 2. Signatures, lues sur les CLASSES compilées — le prof n'a rien à déclarer. On lit AUSSI
    #    les classes imbriquées (Outer$Inner), pour proxifier les objets : le harnais écrit
    #    `new Solution.Rectangle(3, 4).aire()` et l'objet vit, lui, chez l'étudiant.
    klass = os.path.basename(student_file)[:-len(".java")]
    # Classes ANONYMES et LOCALES ecartees (java_nameable_class) : le harnais ne peut pas les
    # nommer, et leur bouchon ne compilait pas.
    class_files = [ident for ident in os.listdir(student_classes) if ident.endswith(".class")]
    # Borne AVANT javap : un inventaire expiré est « interrompu » (outil de la plateforme), ce
    # qui n'est vrai que si le code soumis ne peut pas le provoquer (cf. java_class_count_refusal).
    refusal = java_class_count_refusal(len(class_files))
    if refusal:
        return None, refusal
    # `Moodit*` ecarte a TOUT niveau : une imbriquee `Solution.MooditRpc` masquait, dans la
    # classe principale du bouchon, le runtime du noteur (« cannot find symbol », 0 sur une
    # reponse juste, revue #246).
    binary_names = sorted(ident[:-len(".class")] for ident in class_files
                      if java_listed_class(ident[:-len(".class")]))
    code, expired = run_proc(["javap", "-p", "-cp", student_classes] + binary_names,
                            case_dir, env, LIST_TIMEOUT_S,
                            os.path.join(case_dir, "javap.out"), os.path.join(case_dir, "javap.err"),
                            preexec_compile)
    # Inventaire NON abouti — expiré, ou TUÉ par un signal (OOM du cgroup ou de l'hôte : javap
    # est à oom_score_adj 500) : ce n'est pas le code soumis qui est en cause (JVM froide sur
    # un hôte chargé). Le dire, plutôt que « aucune méthode exploitable », qui accuse la
    # réponse. Non provocable : au plus JAVA_MAX_CLASSES classes, javap 1,1 s et 59 Mo à 256
    # classes (1 CPU, 1 Go).
    if expired or (code is not None and code < 0):
        return None, javap_aborted_message(klass)
    # Plafond LARGE : une signature par ligne, et la troncature « tête + queue » de read_capped
    # retirait celles du milieu dès 64 Kio — méthodes absentes du bouchon, harnais qui ne
    # compile plus. La taille reste bornée par les classes que javac vient d'accepter.
    javap = read_capped(os.path.join(case_dir, "javap.out"), JAVAP_CAP)
    # 3. Le harnais du prof (lu ici : le nom d'une classe soumise homonyme d'un type de java.lang
    #    n'a de bouchon que si le harnais l'emploie, cf. java_api_model).
    harness = ""
    for ident in sorted(os.listdir(src)):
        if ident.endswith(".java"):
            with open(os.path.join(src, ident), "r", encoding="utf-8", errors="replace") as f:
                body_text = f.read()
            if "__MOODIT_HARNAIS__" in body_text:
                harness = body_text.split("__MOODIT_HARNAIS__", 1)[1].lstrip("\n")
    # API ORIENTÉE OBJET : un bouchon par classe et interface, à sa place dans la hiérarchie,
    # génériques, méthodes `void` et objets transmis par poignée compris.
    report = {}
    student_text = blank_code("\n".join(java_sources))
    # Types SCELLÉS (javap -p ne le montre pas) et classes imbriquées PRIVÉES (le bouchon les
    # rend publiques : `new Solution.Noeud(3)` compilait au noteur, pas en vrai) — lus sur le
    # source blanchi.
    sealed_names = frozenset(JAVA_SEALED_DECL.findall(student_text))
    private_nested = set(JAVA_PRIVATE_NESTED.findall(student_text))
    method_list, shapes, stubbed, main_statics = java_api_model(javap, klass, harness, report,
                                                                sealed_names)
    report["partial"] = sorted(set(report.get("partial", ())) | private_nested)
    # API FINALE, toutes classes, avant toute génération et sans regarder le harnais.
    check_relayed_params(method_list, [(s["name"], s.get("ctors") or [], s.get("methods") or [])
                                       for s in shapes],
                         extra=sum(len(m[2]) for s in shapes for m in s.get("statics") or ()),
                         extra_entries=sum(len(s.get("statics") or ()) for s in shapes))
    # Un constructeur SEUL (le constructeur implicite d'une classe sans méthode) n'expose rien
    # que le harnais puisse comparer : pas une API.
    if code != 0 or not (method_list or any(s.get("methods") or s.get("statics")
                                            for s in shapes)):
        return None, ("Aucune méthode statique ni objet exploitable dans la classe "
                      + klass + " (types acceptés : int, long, double, boolean, String, "
                      "objets des classes soumises).")

    # 4. Le NOTEUR : bouchon + harnais du prof + nonce. Aucune ligne de code étudiant.
    # Un harnais qui ATTRAPE une erreur fait contre-vérifier ses réussites (harness_catches).
    # L'égalité n'en a plus besoin : equals, hashCode et toString sont relayés (MooditObjet).
    if harness_catches(harness, "java"):
        EXIT_STATE.verify_pass = True
    # Le harnais nomme une méthode ou une classe dont une surcharge n'est PAS relayée : javac a
    # pu lier son appel à une autre surcharge du bouchon — réussite contre-vérifiée.
    # Une classe de l'API a un supertype hors code soumis (enum compris) : ses méthodes
    # manquent au bouchon, l'objet peut venir d'une fabrique — toute réussite contre-vérifiée.
    # Sémantique que le bouchon ne reproduit pas (JAVA_SEMANTIC_TRIGGERS) : réflexion, fils,
    # `instanceof`.
    # Sur le harnais blanchi ET sur le texte brut : blank_code ne connaît pas les blocs de texte
    # `"""` — un nombre impair de `"` dedans blanchissait tout ce qui suit et masquait tous les
    # déclencheurs. Un mot trouvé dans une chaîne ne fait qu'ajouter une contre-vérification.
    raw_words = set(re.findall(r"\w+", harness))
    if report.get("foreign") or any(harness_mentions(harness, n) or n in raw_words
                                    for n in JAVA_SEMANTIC_TRIGGERS) or any(
            harness_mentions(harness, n) or n in raw_words for n in report.get("partial", ())) \
            or JAVA_SEMANTIC_PATTERNS.search(blank_code(harness)) \
            or JAVA_SEMANTIC_PATTERNS.search(harness) \
            or any(harness_mentions(harness, n) for n in report.get("sfields", ())):
        EXIT_STATE.verify_pass = True
    shadowed = java_shadowed_names(
        [klass] + [s["name"] for s in shapes if "." not in s["name"]], harness)
    if shadowed:
        return None, java_shadowed_message(shadowed)
    write_private(os.path.join(grader_src, klass + ".java"),
                 java_stub_file(klass, method_list, shapes,
                                self_statics={(ident, tuple(types))
                                              for _, ident, types in main_statics}))
    write_private(os.path.join(grader_src, "MooditGrader.java"),
                 java_grader_source(harness, TOKENS.get(case_index) or ""))
    code, expired = run_proc(["javac", "-encoding", "UTF-8", "-d", grader_classes,
                             os.path.join(grader_src, klass + ".java"),
                             os.path.join(grader_src, "MooditGrader.java")],
                            private, grader_build_env(case_dir, env), COMPILE_TIMEOUT_S,
                            os.path.join(private, "nc.out"), os.path.join(private, "nc.err"),
                            preexec_compile)
    if expired or code != 0:
        # Forme que le bouchon ne reproduit pas (champ d'instance, méthodes héritées d'Enum…) :
        # cross_check compile le harnais avec le code soumis et en fait une relecture.
        return None, grader_build_failure(expired, code, "contre la signature du code soumis",
                                          read_capped(os.path.join(private, "nc.err")))

    # 5. Le serveur de l'étudiant, compilé AVEC ses classes.
    with open(os.path.join(student_src, "MooditServer.java"), "w", encoding="utf-8") as f:
        f.write(java_server_source([klass] + [b for b in binary_names if b != klass], stubbed))
    code, expired = run_proc(["javac", "-encoding", "UTF-8", "-cp", student_classes, "-d", student_classes,
                             os.path.join(student_src, "MooditServer.java")],
                            case_dir, env, COMPILE_TIMEOUT_S,
                            os.path.join(case_dir, "sc.out"), os.path.join(case_dir, "sc.err"),
                            preexec_compile)
    if expired or (code is not None and code < 0):
        # Expirée ou tuée : avec au plus JAVA_MAX_CLASSES classes soumises, ce javac prend 2 s
        # (mesuré, 1 CPU) : le code soumis ne peut pas le pousser au délai, c'est la plateforme.
        return None, (TOOL_ABORTED + " : la compilation du serveur RPC (javac) n'a pas fini "
                      "(temps limite dépassé ou compilateur arrêté). Le code soumis n'est pas "
                      "en cause : la correction est à rejouer.")
    if code != 0:
        return None, "Erreur interne du noteur (serveur RPC)"

    # 6. CLOISONNEMENT : chacun chez soi, 700. L'étudiant ne peut pas lire le noteur (ni son
    #    binaire, ni sa source, ni — UID distinct — sa mémoire) ; le harnais du prof est hors
    #    d'atteinte par construction.
    lock_sources(src)
    for fpath in (grader_src, grader_classes):
        set_owner_mode_tree(fpath, grader_uid(), grader_uid(), 0o700, 0o700)
    # etu_classes a ete rempli par la compilation ETUDIANTE : aucun lien n'y est suivi.
    for fpath in (student_src, student_classes):
        set_owner_mode_tree(fpath, STUDENT_UID, STUDENT_GID, 0o700, 0o700)
    prep_run(case_dir, src)

    # 7. Un HOME et un tmp PAR PROCESSUS, du bon propriétaire : une JVM sans tmpdir inscriptible
    #    ne démarre pas, et faire pointer le noteur dans le work/ de l'étudiant lui donnerait un
    #    point d'écriture commun — exactement ce qu'on cloisonne.
    work = os.path.join(case_dir, "work")
    os.makedirs(work, exist_ok=True)
    os.chmod(work, 0o755)
    student_tmp = student_dir(work, "tmp")
    student_home = student_dir(work, "home")
    grader_private_ready(case_dir)
    grader_tmp = grader_dir(private, "noteur_tmp")
    grader_home = grader_dir(private, "noteur_home")
    g_env = dict(env, HOME=grader_home, TMPDIR=grader_tmp)
    s_env = dict(env, HOME=student_home, TMPDIR=student_tmp)

    # 8. Les deux processus, tubes croisés.
    code, expired, g_err, s_err = run_pair(
        ["java", "-XX:MaxRAMPercentage=35", "--illegal-native-access=deny",
         "--sun-misc-unsafe-memory-access=deny", "-Djava.io.tmpdir=" + grader_tmp,
         "-cp", grader_classes, "MooditGrader"],
        ["java", "-XX:MaxRAMPercentage=35", "--illegal-native-access=deny",
         "--sun-misc-unsafe-memory-access=deny", "-Djava.io.tmpdir=" + student_tmp,
         "-cp", student_classes, "MooditServer"],
        case_dir, g_env, s_env, timeout_s,
        os.path.join(private, "grader.err"), os.path.join(case_dir, "student.err"))
    if expired:
        return CaseOutcome(False, "Interrompu (temps limite dépassé)", ran=True, timed_out=True), None

    # Même verdict que le chemin commun : le message du NOTEUR d'abord — c'est le harnais du
    # prof qui a échoué, et présenter le stderr de l'étudiant désignait le mauvais fautif.
    passed, detail = rpc_verdict(TOKENS.get(case_index) or "", g_err, s_err)
    absent = None if passed else api_absent_member(g_err)
    if absent is not None:
        return None, api_absent_message(absent)
    # Noteur MORT PAR SIGNAL (OOM...) : cause NON CONCLUANTE. Sans ce marquage, un canari
    # « pass » tue par manque de memoire passait pour un canari en echec, et faisait
    # accuser de falsification une soumission dont un vrai cas avait reussi (regle 3 de
    # canary_verdict : il n'accuse plus tant que l'autre canari est confirme).
    grader_dead = grader_killed(code, passed)
    note_grader_output_lost(code, passed, os.path.join(private, "grader.err"))
    return CaseOutcome(passed, detail, ran=True, killed=grader_dead), None


def run_csharp_rpc(case_dir, env, timeout_s, case_index):
    """Notation NON FALSIFIABLE d'un cas C# : harnais booléen, deux assemblages, deux UID.

    mono autorise l'appel natif et la réflexion — c'est exactement pourquoi le noteur est
    AILLEURS : il n'y a plus rien à détourner ni à inspecter dans le processus de l'étudiant.
    L'API vient de l'assemblage COMPILÉ du code soumis (inventaire par réflexion, cf.
    cs_api_model), comme celle de Java vient de javap : le code de départ n'y sert plus."""
    src = os.path.join(case_dir, "src")
    student_source = ""
    for ident in sorted(os.listdir(src)):
        if ident == "solution.cs":
            with open(os.path.join(src, ident), "r", encoding="utf-8", errors="replace") as f:
                student_source = f.read()
    # 1. Le code soumis compilé SEUL d'abord (cf. run_c_rpc) : son échec est un 0, tout échec
    #    après lui va à l'enseignant.
    lock_src_dir(case_dir)
    build_area = student_build_dir(case_dir)
    alone_src = os.path.join(build_area, "seul.cs")
    with open(alone_src, "w", encoding="utf-8") as f:
        f.write(student_source)
    set_owner_mode(alone_src, STUDENT_UID, STUDENT_GID, 0o600)
    alone_dll = os.path.join(build_area, "seul.dll")
    code, expired = compile_student(["mcs", "-target:library", "-out:" + alone_dll, alone_src],
                                    build_area, student_build_env(build_area), case_dir,
                                    [alone_src], os.path.join(case_dir, "seul.out"),
                                    os.path.join(case_dir, "seul.err"), alone_dll)
    if expired or code != 0:
        return None, (STUDENT_BUILD_ERROR + " :\n"
                      + (read_capped(os.path.join(case_dir, "seul.err"))
                         or read_capped(os.path.join(case_dir, "seul.out")))[:1500])
    harness = harness_rpc_body(case_dir) or ""
    # Un harnais qui ATTRAPE une exception : une exception du code soumis lui arrive relancée par
    # le noteur (MooditRpc.Leve), du type le plus proche connu — ses réussites sont
    # contre-vérifiées, comme en Java et en Go.
    if harness_catches(harness, "csharp"):
        EXIT_STATE.verify_pass = True

    # 2. Le SERVEUR (code soumis + aiguillage par réflexion), compilé sous l'UID étudiant, dans
    #    son chantier : il ne nomme aucun type soumis, il ne dépend donc d'aucune extraction.
    student_src = os.path.join(build_area, "serveur.cs")
    student_copy = os.path.join(build_area, "solution_etu.cs")
    with open(student_copy, "w", encoding="utf-8") as f:
        f.write(student_source)
    with open(student_src, "w", encoding="utf-8") as f:
        f.write(cs_server_source())
    for fpath in (student_copy, student_src):
        set_owner_mode(fpath, STUDENT_UID, STUDENT_GID, 0o600)
    student_bin = os.path.join(build_area, "etu.exe")
    outputs = (os.path.join(case_dir, "cc.out"), os.path.join(case_dir, "cc.err"))
    code, expired = compile_student(
        ["mcs", "-main:MooditSrv.MooditServer", "-out:" + student_bin, student_src, student_copy],
        build_area, student_build_env(build_area), case_dir, [student_src, student_copy], *outputs,
        student_bin)
    if expired or code != 0:
        stderr_text = read_capped(outputs[1]) or read_capped(outputs[0])
        # Le code soumis compile seul : c'est le serveur généré qui ne compile pas. Expirée :
        # même traitement qu'un code soumis trop long à l'exécution (timed_out, execute_case),
        # PAS « interrompu » — cette compilation contient le code soumis, qui peut la faire
        # durer (compilé seul juste sous le délai) : une interruption sans note lui offrirait
        # des essais gratuits (cf. platform_aborted).
        if expired:
            return None, STUDENT_BUILD_ERROR + " :\n" + stderr_text[:1500]
        return None, api_mismatch_message(stderr_text)

    # 3. INVENTAIRE de l'API (`--api`), sous l'UID étudiant : métadonnées seules — aucun
    #    constructeur statique, aucune valeur de champ, aucun attribut du code soumis ne
    #    s'exécute. Sa sortie est néanmoins écrite par ce processus : cs_api_model valide tout.
    api_out = os.path.join(case_dir, "api.out")
    code, expired = run_proc(["mono", student_bin, "--api"], build_area,
                             student_build_env(build_area), LIST_TIMEOUT_S, api_out,
                             os.path.join(case_dir, "api.err"), preexec_student_compile)
    # Expiré ou TUÉ par un signal (OOM) : outil de la plateforme, non provocable (métadonnées
    # d'au plus 100 Ko de code) — interrompu, comme un javap qui n'aboutit pas.
    if expired or (code is not None and code < 0):
        return None, cs_inventory_aborted_message()
    if code != 0:
        return None, api_mismatch_message("inventaire de l'API par réflexion impossible :\n"
                                          + read_capped(os.path.join(case_dir, "api.err")))
    model = cs_api_model(read_capped(api_out, JAVAP_CAP))
    # API FINALE, toutes classes, implémentations d'interfaces recopiées comprises, avant toute
    # génération et sans regarder le harnais.
    entries, params = cs_model_size(model)
    check_relayed_params(extra=params, extra_entries=entries)
    # Une question POO n'a AUCUNE méthode statique : son API, c'est le constructeur et les
    # méthodes d'instance. Le contrôle porte sur le CODE SOUMIS SEUL, jamais sur ce que le
    # harnais désigne : même critère pour canaris et cas réels.
    if not cs_model_has_api(model):
        return None, ("Aucune méthode exploitable dans le code soumis : ni méthode, ni "
                      "constructeur, ni propriété aux types transportables (nombres, booléens, "
                      "caractères, chaînes, objets et structures du code soumis).")

    # 4. Le NOTEUR : bouchons de tout le code soumis + harnais + nonce, dans son dossier privé.
    private = grader_private_dir(case_dir)      # hors de la vue du code soumis (GRADER_PRIVATE)
    grader_src = os.path.join(private, "noteur.cs")
    write_private(grader_src, cs_grader_source(harness, TOKENS.get(case_index) or "", model))
    grader_bin = os.path.join(private, "noteur.exe")
    require_box_room()  # la compilation soumise a pu remplir /box
    outputs = (os.path.join(private, "cc.out"), os.path.join(private, "cc.err"))
    code, expired = run_proc(["mcs", "-main:MooditGrader", "-out:" + grader_bin, grader_src],
                             private, grader_build_env(case_dir, env), COMPILE_TIMEOUT_S, *outputs,
                             preexec_compile)
    if expired or code != 0:
        return None, grader_build_failure(expired, code, "contre la signature du code soumis",
                                          read_capped(outputs[1]) or read_capped(outputs[0]))
    set_owner_mode(student_copy, STUDENT_UID, STUDENT_GID, 0o600)   # dans SON chantier
    return finish_rpc_pair(case_dir, env, timeout_s, case_index,
                           grader_src, grader_bin, student_src, student_bin,
                           grader_cmd=["mono", grader_bin], student_cmd=["mono", student_bin])


def cs_inventory_aborted_message():
    """Message d'un inventaire C# (`--api`) expiré ou tué : commence par TOOL_ABORTED, pour que le
    cas soit INTERROMPU (cf. platform_aborted) et non noté. FONCTION PURE (testée)."""
    return (TOOL_ABORTED + " : l'inventaire de l'API du code soumis (réflexion) a dépassé "
            + str(LIST_TIMEOUT_S) + " s ou a été arrêté (machine de correction chargée). Le "
            "code soumis n'est pas en cause : la correction est à rejouer.")


def run_rust_rpc(case_dir, env, timeout_s, case_index):
    """Notation NON FALSIFIABLE d'un cas Rust : harnais booléen, deux binaires, deux UID.

    Le harnais n'est plus dans le MÊME FICHIER que le code étudiant : `include_str!` n'a plus
    rien à inclure, et il n'y a plus de nonce dans ce processus."""
    src = os.path.join(case_dir, "src")
    student_source = ""
    for ident in sorted(os.listdir(src)):
        if ident == "solution.rs":
            with open(os.path.join(src, ident), "r", encoding="utf-8", errors="replace") as f:
                student_source = f.read()
    # Le code soumis compilé SEUL d'abord (cf. run_c_rpc), en bibliothèque : un `main` y est
    # permis sans être exigé, et les métadonnées suffisent à vérifier qu'il compile.
    lock_src_dir(case_dir)
    build_area = student_build_dir(case_dir)
    alone_src = os.path.join(build_area, "seul.rs")
    with open(alone_src, "w", encoding="utf-8") as f:
        f.write(student_source)
    set_owner_mode(alone_src, STUDENT_UID, STUDENT_GID, 0o600)
    alone_meta = os.path.join(build_area, "libseul.rmeta")
    code, expired = compile_student(
        ["rustc", "--edition", "2021", "--crate-type", "lib", "--crate-name", "seul",
         "--emit=metadata", "-o", alone_meta, alone_src],
        build_area, student_build_env(build_area), case_dir, [alone_src],
        os.path.join(case_dir, "seul.out"), os.path.join(case_dir, "seul.err"), alone_meta)
    if expired or code != 0:
        return None, (STUDENT_BUILD_ERROR + " :\n"
                      + read_capped(os.path.join(case_dir, "seul.err"))[:1500])
    student_extraction = blank_code(student_source, rust=True)
    return run_with_api_sources(lambda from_start: rust_rpc_attempt(
        case_dir, env, timeout_s, case_index, student_source,
        blank_code(START_CODE, rust=True) if from_start else student_extraction), case_dir)


def rust_rpc_attempt(case_dir, env, timeout_s, case_index, student_source, extraction):
    """run_rust_rpc avec l'API lue dans `extraction` (énoncé ou code soumis, blanchi)."""
    method_list = rust_signatures(extraction)
    obj_list = rust_object_api(extraction)
    check_relayed_params(method_list, obj_list)
    # Source NETTOYEE, comme les signatures : lue brute, une virgule ou une fin de ligne
    # dans un commentaire de champ faisait perdre des champs, et le litteral du harnais
    # ne compilait plus.
    field_list = rust_capture_fields(extraction)
    if not (method_list or obj_list):
        return None, ("Aucune fonction exploitable dans l'API (code de départ de l'énoncé, ou "
                      "code soumis ; types acceptés : i32, i64, f64, bool, String).")
    harness = harness_rpc_body(case_dir) or ""
    check_rust_ambiguous_calls(extraction, harness)

    lock_src_dir(case_dir)
    build_area = student_build_dir(case_dir)
    student_src = os.path.join(build_area, "etu.rs")
    private = grader_private_dir(case_dir)      # hors de la vue du code soumis (GRADER_PRIVATE)
    grader_src = os.path.join(private, "noteur.rs")
    with open(student_src, "w", encoding="utf-8") as f:
        f.write(rust_server_source(method_list, student_source, obj_list, field_list))
    set_owner_mode(student_src, STUDENT_UID, STUDENT_GID, 0o600)
    write_private(grader_src,
                 rust_grader_source(method_list, harness, TOKENS.get(case_index) or "", obj_list, field_list))
    student_bin = os.path.join(build_area, "etu_bin")
    grader_bin = os.path.join(private, "noteur_bin")
    # Compilation etudiante sous SON UID, dans SON chantier : `include_str!("noteur.rs")`
    # embarquait harnais et nonce quand rustc tournait en root a cote du noteur.
    for source, out_value, label, cwd_c, env_c, preexec_c in (
            (student_src, student_bin, "code soumis", build_area, student_build_env(build_area),
             None),
            (grader_src, grader_bin, "harnais", private, grader_build_env(case_dir, env),
             preexec_compile)):
        cmd = ["rustc", "-O", "--edition", "2021", source, "-o", out_value]
        # Sorties du NOTEUR dans son dossier privé (cf. GRADER_PRIVATE).
        out_dir = case_dir if label == "code soumis" else private
        outputs = (os.path.join(out_dir, "cc.out"), os.path.join(out_dir, "cc.err"))
        if label == "harnais":
            require_box_room()  # la compilation soumise a pu remplir /box
        if label == "code soumis":
            code, expired = compile_student(cmd, cwd_c, env_c, case_dir, [source], *outputs,
                                            out_value)
        else:
            code, expired = run_proc(cmd, cwd_c, env_c, COMPILE_TIMEOUT_S, *outputs, preexec_c)
        if expired or code != 0:
            stderr_text = read_capped(outputs[1])
            if label == "harnais":
                return None, grader_build_failure(expired, code, "contre le code soumis",
                                                  stderr_text)
            # Le code soumis compile seul : c'est le serveur généré qui ne compile pas.
            # Expirée : même traitement qu'un code soumis trop long à l'exécution (timed_out,
            # execute_case), PAS « interrompu » — cette compilation contient le code soumis, qui
            # peut la faire durer (compilé seul juste sous le délai) : une interruption sans
            # note lui offrirait des essais gratuits (cf. platform_aborted).
            if expired:
                return None, STUDENT_BUILD_ERROR + " :\n" + stderr_text[:1500]
            return None, api_mismatch_message(stderr_text)
    return finish_rpc_pair(case_dir, env, timeout_s, case_index,
                           grader_src, grader_bin, student_src, student_bin)


def rpc_verdict(tok, g_err, s_err):
    """Verdict d'un cas noté par le COUPLE noteur/étudiant. FONCTION PURE (testée).

    Le nonce du cas n'est détenu que par le noteur, qui ne l'émet sur SON stderr que si le harnais
    du prof a renvoyé vrai : sans nonce, échec (fail-closed), y compris si le noteur a planté ou
    si aucun jeton n'a été armé. Le détail privilégie le message du NOTEUR — c'est lui qui sait
    pourquoi le harnais a échoué ; le stderr de l'étudiant ne vient qu'ensuite, et il est choisi
    par lui, donc jamais présenté comme la cause."""
    # LIGNE EXACTE, pas une sous-chaine : les noteurs relaient des messages d erreur dont le
    # texte vient de l etudiant — en sous-chaine, toute fuite du nonce devenait un « reussi »
    # des que ce texte le contenait. Le noteur emet le nonce encadre de sauts de ligne, et les
    # relais remplacent \n/\r par des espaces : un texte relaye ne peut pas fabriquer de ligne.
    passed = bool(tok) and any(
        src_line.rstrip(chr(13)) == tok for src_line in (g_err or "").split(chr(10)))
    if passed:
        return True, None
    detail = (first_lines(g_err or "", r"^\[MOODIT\]")
              or first_lines(s_err or "", r".")
              or "Le harnais a renvoyé faux")
    return False, detail


def finish_rpc_pair(case_dir, env, timeout_s, case_index, grader_src, grader_bin, student_src, student_bin,
                    grader_cmd=None, student_cmd=None):
    """Cloisonne les deux programmes, les lance en couple, rend le verdict.

    Partie COMMUNE à C/C++, Rust, Go (sources et binaires en DOSSIERS de module) et C# (lancés
    par mono : grader_cmd / student_cmd) — tout langage sauf Java : chacun chez soi en 700 sous
    son UID, puis le nonce du noteur fait le verdict."""
    lock_sources(os.path.join(case_dir, "src"))
    for fpath, uid, mode in ((grader_src, grader_uid(), 0o600), (grader_bin, grader_uid(), 0o500),
                              (student_src, STUDENT_UID, 0o600), (student_bin, STUDENT_UID, 0o500)):
        if os.path.isdir(fpath) and not os.path.islink(fpath):
            # Go travaille par MODULE : on cloisonne le dossier entier, récursivement.
            set_owner_mode_tree(fpath, uid, uid, 0o600, 0o700)
            continue
        # Sans suivre de lien : la source et le programme de l'etudiant vivent dans son
        # chantier.
        set_owner_mode(fpath, uid, uid, mode)
    prep_run(case_dir, os.path.join(case_dir, "src"))
    work = os.path.join(case_dir, "work")
    os.makedirs(work, exist_ok=True)
    os.chmod(work, 0o755)
    student_tmp = student_dir(work, "tmp")
    # Binaire, source, TMP et stderr du noteur : dans son dossier privé, que le code soumis ne
    # traverse pas (cf. GRADER_PRIVATE). Son cwd (case_dir) est le même pour tous les cas.
    private = grader_private_ready(case_dir)
    grader_tmp = grader_dir(private, "noteur_tmp")
    code, expired, g_err, s_err = run_pair(
        grader_cmd or [grader_bin], student_cmd or [student_bin], case_dir,
        dict(env, HOME=grader_tmp, TMPDIR=grader_tmp), dict(env, HOME=student_tmp, TMPDIR=student_tmp),
        timeout_s, os.path.join(private, "grader.err"), os.path.join(case_dir, "student.err"))
    if expired:
        return CaseOutcome(False, "Interrompu (temps limite dépassé)", ran=True, timed_out=True), None
    passed, detail = rpc_verdict(TOKENS.get(case_index) or "", g_err, s_err)
    absent = None if passed else api_absent_member(g_err)
    if absent is not None:
        return None, api_absent_message(absent)
    # Noteur MORT PAR SIGNAL (OOM...) : cause NON CONCLUANTE. Sans ce marquage, un canari
    # « pass » tue par manque de memoire passait pour un canari en echec, et faisait
    # accuser de falsification une soumission dont un vrai cas avait reussi.
    grader_dead = grader_killed(code, passed)
    note_grader_output_lost(code, passed, os.path.join(private, "grader.err"))
    return CaseOutcome(passed, detail, ran=True, killed=grader_dead), None


# ───────────── C et C++ : API lue par clang (cpp_api.py), POO complète en C++ ─────────────
# L'API n'est plus devinée dans le texte : libclang lit le code soumis (préprocesseur compris)
# et en sort l'inventaire — fonctions, classes, hiérarchie, templates, surcharges, valeurs par
# défaut, champs, enums, exceptions. En C++, les bouchons reproduisent tout (polymorphisme,
# templates instanciés pour ce qu'emploie le harnais, copie, déplacement, affectation et
# destruction relayées : vraie sémantique de valeur), et le serveur relaie les exceptions.
CPP_API = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cpp_api.py")


CPP_SCALARS = {
    "int", "long", "long long", "short", "unsigned int", "unsigned long", "unsigned long long",
    "unsigned short", "double", "float", "long double", "bool", "char", "signed char",
    "unsigned char",
}


# Nom C++ accepté dans le noteur : identifiant ASCII, ni réservé à l'implémentation (`__`,
# `_Majuscule`), ni préfixé `moodit` (runtime du noteur et du serveur). Tout nom qui entre dans
# le noteur passe par là : rien d'autre du code soumis n'y est recopié.
CPP_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,200}\Z")
# Opérateurs relayés (membres ou libres), écrits tels quels après `operator`.
CPP_OPERATORS = frozenset("""
== != < > <= >= + - * / % ^ & | ~ ! += -= *= /= %= ^= &= |= << >> <<= >>= && || ++ -- [] ()
""".split()) | {"="}
# Exceptions de la bibliothèque standard relayées par leur type (cpp_api : déclarées dans le code
# soumis ; le noteur inclut <stdexcept>), de la plus précise à la plus générale.
CPP_STD_EXCEPTIONS = ("out_of_range", "invalid_argument", "length_error", "domain_error",
                      "range_error", "overflow_error", "underflow_error", "logic_error",
                      "runtime_error", "exception")


def cpp_plain_hierarchy(model):
    """Une BASE d'un type soumis n'a pas de destructeur virtuel (ni le sien ni hérité) : les
    bouchons, eux, détruisent toujours par `virtual ~Objet` et le serveur par le type dynamique
    — `delete` par la base, et sans aucun virtuel `typeid` / `dynamic_cast`, réussissaient.
    FONCTION PURE (testée)."""
    memo = {}

    def virtual_dtor(usr, depth=0):
        if usr in memo:
            return memo[usr]
        memo[usr] = True                             # garde contre un cycle
        t = model.types.get(usr)
        ok = t is None or bool(t.get("virtual_dtor") or t.get("stdbase")) or (
            depth < MAX_ANCESTORS and any(virtual_dtor(b[0][1], depth + 1)
                                          for b in t.get("bases_all") or ()))
        memo[usr] = ok
        return ok

    return any(not virtual_dtor(b[0][1]) for t in model.types.values()
               for b in t.get("bases_all") or ())


# Mots du harnais qui interrogent la REPRÉSENTATION du type (le bouchon dérive de
# `virtual moodit::Objet` et porte des mandataires de champ) — avec `std::is_…` / `std::has_…`
# (run_c_rpc) : réussites contre-vérifiées.
CPP_SEMANTIC_TRIGGERS = ("sizeof", "alignof", "offsetof", "noexcept", "typeid", "dynamic_cast",
                         "is_polymorphic_v", "has_virtual_destructor_v")


# Noms de surcharges non publiques lus dans l'inventaire (borne, cpp_api en rend autant).
CPP_MAX_RISK_NAMES = 256


def cpp_name_ok(name):
    """Nom utilisable dans le noteur (CPP_NAME). PURE (testée)."""
    return (isinstance(name, str) and CPP_NAME.match(name) is not None
            and not name.lower().startswith("moodit") and CPP_IMPL_RESERVED.search(name) is None)


def cpp_member_name_ok(name):
    """Nom de fonction ou de méthode : identifiant, ou `operator` suivi d'un opérateur relayé."""
    if isinstance(name, str) and name.startswith("operator") and not cpp_name_ok(name):
        return name[len("operator"):].strip() in CPP_OPERATORS
    return cpp_name_ok(name)


def cpp_std_exception(name):
    return isinstance(name, str) and name in CPP_STD_EXCEPTIONS


def cpp_scalar(name):
    """Type scalaire C++ transportable (CPP_SCALARS)."""
    return isinstance(name, str) and name in CPP_SCALARS


def cpp_names_ok(names):
    """Liste de noms C++ valides (espace de noms, chemin d'un `using`)."""
    return isinstance(names, list) and len(names) <= 32 and all(cpp_name_ok(n) for n in names)


class CppModel:
    """Modèle C++ de l'inventaire de cpp_api.py : VALIDÉ ici (noms, références de type), car
    l'inventaire est produit sous l'UID étudiant. Une entrée invalide est écartée, jamais
    recopiée."""

    def __init__(self, inv):
        inv = inv if isinstance(inv, dict) else {}

        def listed(key):
            value = inv.get(key)
            return value if isinstance(value, list) else []
        raw = [t for t in listed("types") if isinstance(t, dict)]
        self.std_exceptions = [e for e in listed("std_exceptions") if cpp_std_exception(e)]
        # Espaces de noms `inline` du code soumis (chemins), recréés tels quels au noteur.
        self.inline_ns = frozenset(tuple(n) for n in listed("inline_ns")
                                   if isinstance(n, list) and n and cpp_names_ok(n))
        self.types = {}
        named = set()
        for t in raw:
            # Même nom qualifié deux fois (`struct P` global et celui d'un espace ANONYME, rendu
            # transparent) : le premier seulement — deux bouchons `::P` ne compilaient pas.
            qual = (repr(t.get("ns")), t.get("name"), t.get("outer"))
            if qual in named:
                continue
            named.add(qual)
            if (t.get("skip") or not isinstance(t.get("usr"), str) or not cpp_name_ok(t.get("name"))
                    or not cpp_names_ok(t.setdefault("ns", []))
                    or not (t.setdefault("outer", None) is None or isinstance(t["outer"], str))
                    or t.get("kind") not in ("class", "struct", "union", "enum")):
                continue
            t.setdefault("tparams", [])
            if t["tparams"] is None or not all(
                    isinstance(p, list) and len(p) >= 2 and cpp_name_ok(p[1])
                    and (p[0] == "type" or (p[0] == "value" and len(p) >= 3 and cpp_scalar(p[2])))
                    for p in t["tparams"]):
                continue
            for p in t["tparams"]:
                while len(p) < 4:
                    p.append(None)
            self.types[t["usr"]] = t
        # Englobants : présents, finis, ni template ni union (définition hors de l'englobant).
        changed = True
        while changed:
            changed = False
            for usr, t in list(self.types.items()):
                outer = t.get("outer")
                chain, cur, ok = set(), outer, True
                while cur is not None:
                    if cur in chain or cur not in self.types or self.types[cur]["tparams"] or \
                            self.types[cur]["kind"] in ("enum", "union") or len(chain) > 32:
                        ok = False
                        break
                    chain.add(cur)
                    cur = self.types[cur].get("outer")
                if not ok or (t["tparams"] and outer is not None):
                    del self.types[usr]
                    changed = True
        for t in self.types.values():
            if t["kind"] == "enum":
                t["values"] = [v for v in t.get("values") or []
                               if isinstance(v, list) and len(v) == 2 and cpp_name_ok(v[0])
                               and isinstance(v[1], int)]
                t["underlying"] = t.get("underlying") if cpp_scalar(t.get("underlying")) else None
                continue
            for key, kind in (("ctors", dict), ("methods", dict), ("fields", dict), ("bases", list),
                              ("deleted", str), ("member_usings", dict)):
                t[key] = [x for x in t.get(key) or [] if isinstance(x, kind)] \
                    if isinstance(t.get(key) or [], list) else []
        # `using` du code soumis reportés devant le harnais : seulement ceux de SES espaces de
        # noms (`using namespace outils;`, `using outils::carre;`). Un `using namespace std;`
        # soumis n'y entre pas : avec les en-têtes du noteur, une fonction soumise `plus` ou
        # `divides` deviendrait ambiguë dans le harnais (std::plus de <functional>).
        own = {tuple(t["ns"][:k]) for t in self.types.values() for k in range(1, len(t["ns"]) + 1)}
        own |= {tuple(f["ns"][:k]) for f in listed("functions") if isinstance(f, dict)
                and cpp_names_ok(f.get("ns", [])) for k in range(1, len(f.get("ns", [])) + 1)}
        valid = [u for u in listed("usings")
                 if isinstance(u, list) and len(u) == 2 and u[0] in ("namespace", "decl")
                 and u[1] and cpp_names_ok(u[1])]
        self.usings = [u for u in valid
                       if tuple(u[1] if u[0] == "namespace" else u[1][:-1]) in own]
        # `using namespace std;` / `using std::string;` du code soumis : le harnais écrit
        # `string` comme dans le programme direct. Repris DANS le corps du harnais seulement
        # (cpp_harness_usings), où un `using ::nom;` par nom soumis qu'il emploie fait gagner le
        # nom de l'étudiant — sans ambiguïté avec un en-tête que seul le noteur inclut.
        self.std_usings = [u for u in valid if u[1][0] == "std"
                           and (u[0] == "decl" or u[1] == ["std"])]
        # Arguments PAR DÉFAUT des templates : un entier pour un paramètre valeur ; pour un
        # paramètre type, un type retenu ou un paramètre PRÉCÉDENT (`class U = T`). Recopiés
        # tels quels dans la déclaration anticipée : non validés, ils y injectaient du texte (ou
        # levaient KeyError sur un type écarté). Un défaut écarté retire aussi ceux qui le
        # précèdent : en C++, les défauts sont en queue.
        for t in self.types.values():
            tps = t["tparams"]
            for k, p in enumerate(tps):
                d = p[3]
                if d is None:
                    continue
                if p[0] == "value":
                    ok = (isinstance(d, list) and len(d) == 2 and d[0] == "v"
                          and isinstance(d[1], int) and not isinstance(d[1], bool))
                    if ok:
                        p[3] = d = ["v", cpp_norm_value(p[2], d[1])]
                else:
                    ok = (d != "void" and not (isinstance(d, list) and d and d[0] in ("v", "cstr", "cptr"))
                          and self.ref_ok(d, k, 0))
                if not ok:
                    p[3] = None
            missing = False
            for p in reversed(tps):
                if p[3] is None:
                    missing = True
                elif missing:
                    p[3] = None
        # Références de type : toutes vers des types retenus, paramètres de template existants.
        for t in self.types.values():
            if t["kind"] == "enum":
                continue
            nt = len(t["tparams"])
            t["methods"] = [m for m in t["methods"] if self.entry_ok(m, nt, True)]
            t["ctors"] = [c for c in t["ctors"] if self.params_ok(c.get("params"), nt)]
            # Champ RÉFÉRENCE (`int &cible;`, `const std::string &nom;`) : vu comme l'objet visé
            # — `Champ<int &>` ne compilait pas (valeurs par défaut), et une référence const
            # n'est pas const-qualifiée pour clang (le serveur écrivait `s->nom = v`). Une
            # référence const est en lecture seule ; une `&&` est écartée.
            for f in t["fields"]:
                ft = f.get("type")
                if isinstance(ft, list) and len(ft) == 2 and ft[0] in ("ref", "cref"):
                    f["type"] = ft[1]
                    f["reference"] = True  # pas d'initialisation d'agrégat relayée
                    if ft[0] == "cref":
                        f["const"] = True
            t["fields"] = [f for f in t["fields"]
                           if cpp_name_ok(f.get("name")) and self.ref_ok(f.get("type"), nt, 0)
                           and f.get("type") != "void"
                           and not (isinstance(f.get("type"), list) and f["type"][0] == "rref")]
            # TOUTES les bases qui sont des types soumis, avec leur accès et leur virtualité : le
            # bouchon reproduit la hiérarchie telle quelle (la recherche des noms du harnais est
            # celle du code soumis). Une base de la bibliothèque standard parmi
            # CPP_STD_EXCEPTIONS est gardée à part (bouchon dérivé).
            t["bases_all"] = [[b[0], b[1], bool(b[2]) if len(b) > 2 else False] for b in t["bases"]
                              if len(b) >= 2 and b[1] in ("public", "protected", "private")
                              and self.ref_ok(b[0], nt, 0) and not isinstance(b[0], str)
                              and b[0][0] == "t"]
            # Une même base directe deux fois : le code soumis ne compilerait pas.
            if len({repr(b[0]) for b in t["bases_all"]}) != len(t["bases_all"]):
                t["bases_all"] = []
            t["pubbases"] = [b[0] for b in t["bases_all"] if b[1] == "public"]
            t["stdbase"] = next((b[0][1] for b in t["bases"]
                                 if len(b) >= 2 and b[1] == "public"
                                 and isinstance(b[0], list) and len(b[0]) == 2
                                 and b[0][0] == "std" and cpp_std_exception(b[0][1])), None)
            # `using Base::membre;` : reproduit dans le bouchon, même accès (base vérifiée plus
            # bas, une fois tous les types lus : elle peut être indirecte, `using B::A::f;`).
            t["member_usings"] = [u for u in t["member_usings"]
                                  if isinstance(u.get("base"), list) and len(u["base"]) == 3
                                  and u["base"][0] == "t" and isinstance(u["base"][2], list)
                                  and u.get("access") in ("public", "protected", "private")
                                  and (u.get("ctor") is True or (u.get("ctor") is False
                                       and cpp_member_name_ok(u.get("name"))))]
            t["deleted"] = [d for d in t["deleted"] if isinstance(d, str)]
            for flag in ("abstract", "polymorphic", "final", "has_user_ctor", "move_user",
                         "copy_user"):
                t[flag] = bool(t.get(flag))
            if t.get("move_nothrow") not in (True, False):
                t["move_nothrow"] = None
            if t.get("nt") not in (True, False):
                t["nt"] = None

            # Affectation de copie ou de déplacement soumise : le bouchon a la sienne (relayée).
            def own_assign(m, usr=t["usr"]):
                if m["name"] != "operator=" or len(m["params"]) != 1:
                    return False
                p = m["params"][0][0]
                inner = p[1] if not isinstance(p, str) and p[0] in ("cref", "ref", "rref") else p
                return not isinstance(inner, str) and inner[0] == "t" and inner[1] == usr

            # Affectation soumise qui n'a PAS la forme du bouchon (`P &operator=(const P &)` /
            # `(P &&)`, rend `*this`) : paramètre par valeur (copie-échange), retour par valeur
            # ou `void` — `(a = b) = c` ou `a = b = c` se comportaient autrement au noteur.
            # Marquée : réussites contre-vérifiées (cpp_odd_special_members).
            def odd_assign(m, usr=t["usr"]):
                p, r = m["params"][0][0], m.get("ret")
                by_ref = not isinstance(p, str) and p[0] in ("cref", "rref")
                returns_self = (not isinstance(r, str) and isinstance(r, list) and len(r) == 2
                                and r[0] == "ref" and not isinstance(r[1], str)
                                and r[1][0] == "t" and r[1][1] == usr)
                return not (by_ref and returns_self)
            # Idem : conversion NON const (le bouchon la déclare const — `operator int()` appelé
            # sur un `const P` compilait au noteur) ; constructeur de copie `P(P &)` (le bouchon
            # a `P(const P &)`).
            t["odd_special"] = (any(own_assign(m) and odd_assign(m) for m in t["methods"])
                                or any(m.get("conversion") and not m.get("const")
                                       for m in t["methods"])
                                or any(len(c["params"]) == 1 and not isinstance(
                                    c["params"][0][0], str) and c["params"][0][0][0] == "ref"
                                    and not isinstance(c["params"][0][0][1], str)
                                    and c["params"][0][0][1][0] == "t"
                                    and c["params"][0][0][1][1] == t["usr"]
                                    for c in t["ctors"]))
            t["methods"] = [m for m in t["methods"] if not own_assign(m)]
            for k, m in enumerate(t["methods"]):
                m["id"] = k
        # Dédoublonnage (déclaration puis définition) : même nom, mêmes paramètres.
        seen, funcs = {}, []
        # Nom présent DANS et HORS d'un espace anonyme du même espace : le serveur appelle
        # `::f(…)` qualifié, et la recherche qualifiée n'entre dans l'anonyme que si l'espace
        # nommé ne déclare rien de ce nom — `f(double)` anonyme partait vers `f(int)` et un code
        # faux RÉUSSISSAIT. Nom écarté (pas de bouchon : le harnais ne compile pas, relecture).
        anon_sides = collections.defaultdict(set)
        for f in listed("functions"):
            if isinstance(f, dict) and isinstance(f.get("ns"), list):
                anon_sides[(repr(f["ns"]), f.get("name"))].add(f.get("anon") is True)
        mixed = {k for k, sides in anon_sides.items() if len(sides) > 1}
        for f in listed("functions"):
            if not isinstance(f, dict) or not self.entry_ok(f, 0, False) \
                    or not cpp_names_ok(f.setdefault("ns", [])) \
                    or (repr(f["ns"]), f.get("name")) in mixed:
                continue
            # Paramètres de template SANS leurs noms ni leurs défauts : `template <class T, class
            # U = int> T id(T);` puis `template <class T, class U> T id(T a) {…}` (le défaut
            # n'est écrit qu'une fois) ou des noms différents étaient deux entrées, jugées
            # ambiguës — plus aucun bouchon, le noteur ne compilait pas. Défauts fusionnés.
            key = (tuple(f["ns"]), f["name"], repr([p[0] for p in f["params"]]),
                   repr([(p[0], p[2] if p[0] == "value" else None) for p in f["tparams"]]))
            if key in seen:
                g = seen[key]
                g["params"] = [[a[0], a[1] or b[1]] for a, b in zip(g["params"], f["params"])]
                for a, b in zip(g["tparams"], f["tparams"]):
                    while len(a) < len(b):
                        a.append(None)
                    if len(b) > 3 and a[3] is None:
                        a[3] = b[3]
                    if len(b) > 4:
                        a[4] = a[4] is True or b[4] is True
                continue
            seen[key] = f
            funcs.append(f)
        # `main` du code soumis : renommé dans le serveur, jamais relayé.
        self.functions = [f for f in funcs if not (f["name"] == "main" and not f["ns"])]
        for k, f in enumerate(self.functions):
            f["id"] = k

        # Constructeurs hérités (`using Base::Base;`) : ceux de la base, copie et déplacement
        # exceptés (jamais hérités), deviennent ceux de la dérivée — le serveur construit la
        # dérivée (`new D(…)`), jamais la base.
        def ancestors(t, args=None, depth=0):
            out = []
            for b, _a, _v in t.get("bases_all", []) if depth < 32 else ():
                b = cpp_subst(b, args) if args is not None else b
                out.append(repr(b))
                if b[1] in self.types:
                    out.extend(ancestors(self.types[b[1]], b[2], depth + 1))
            return out

        for t in self.types.values():
            if t["kind"] == "enum":
                continue
            known = set(ancestors(t))
            t["member_usings"] = [u for u in t["member_usings"] if repr(u["base"]) in known]
            for u in t["member_usings"]:
                if u["ctor"] and u["base"][1] in self.types:
                    base = self.types[u["base"][1]]
                    for c in base.get("ctors") or []:
                        if not c.get("copy") and not c.get("move"):
                            params = [[cpp_subst(p[0], u["base"][2]), p[1]] for p in c["params"]]
                            if all(repr(params) != repr(d["params"]) for d in t["ctors"]):
                                t["ctors"].append({"params": params, "copy": False, "move": False,
                                                   "explicit": c.get("explicit", False)})
                                t["has_user_ctor"] = True
            t["member_usings"] = [u for u in t["member_usings"] if not u["ctor"]]

        # Surcharges qui ne diffèrent que par `T &` / `const T &` (ou `T *` / `const T *`) d'un
        # paramètre : le serveur relit l'argument en lvalue NON const, la surcharge `T &`
        # l'emporte là où le vrai C++ prenait `const T &` — noms rapportés (contre-vérifiés).
        self.qual_pairs = set()

        def unqualified(params):
            return re.sub(r"'c(ref|ptr)'", r"'\1'", repr(params))
        for entries in [self.functions] + [t["methods"] for t in self.types.values()
                                           if t["kind"] != "enum"]:
            seen = {}
            for e in entries:
                k = (e["name"], repr(e.get("ns")), unqualified(e.get("params")))
                if k in seen and seen[k] != repr(e.get("params")):
                    self.qual_pairs.add(e["name"])
                seen.setdefault(k, repr(e.get("params")))

        # Surcharges qui ne diffèrent que par la qualification de l'objet (`int valeur() const`
        # et `int valeur()`) : UN bouchon, const s'il en existe une const (appelable sur les
        # deux). Le serveur appelle sur son objet non const, la version que le harnais aurait
        # appelée sur le sien ; deux bouchons identiques ne compilaient pas, et la paire,
        # ambiguë, était écartée — « has no member named » sur une réponse juste.
        for t in self.types.values():
            if t["kind"] == "enum":
                continue
            kept = {}
            # Paire const / non const, MÊME à retours différents (deux bouchons) : à travers un
            # sous-objet (`const Out o; o.in.get()` — le champ du bouchon est une référence non
            # const), le harnais appelle la non-const, le vrai C++ la const. Méthode qualifiée
            # `&` / `&&` : le bouchon ne l'est pas. Noms rapportés (réussites contre-vérifiées).
            quals = collections.defaultdict(set)
            for m in t["methods"]:
                quals[(m["name"], m.get("static", False), repr(m["params"]))].add(
                    bool(m.get("const")))
                if m.get("refq") is True:
                    self.qual_pairs.add(m["name"])
            self.qual_pairs.update(k[0] for k, v in quals.items() if len(v) > 1)
            # Paire qui ne diffère QUE par `&` / `&&` (retours différents : `int get() &`,
            # `long get() &&`) : le bouchon n'a pas de qualification de référence, les deux
            # étaient ambiguës et écartées — « has no member named » bloquait la publication.
            # La première est gardée (nom déjà dans qual_pairs : réussites contre-vérifiées,
            # un échec part en relecture).
            seen_refq, kept_methods = set(), []
            for m in t["methods"]:
                rkey = (m["name"], m.get("static", False), bool(m.get("const")), repr(m["params"]))
                if m.get("refq") is True:
                    if rkey in seen_refq:
                        continue
                    seen_refq.add(rkey)
                kept_methods.append(m)
            t["methods"] = kept_methods
            for m in t["methods"]:
                key = (m["name"], m.get("static", False), repr(m["params"]), repr(m.get("ret")))
                if key in kept:
                    # Le serveur appelle la non-const : sur un objet const, le vrai C++ prend
                    # la const — nom rapporté (réussites contre-vérifiées).
                    if kept[key].get("const", False) != m.get("const", False):
                        self.qual_pairs.add(m["name"])
                    kept[key]["const"] = kept[key].get("const", False) or m.get("const", False)
                else:
                    kept[key] = m
            t["methods"] = list(kept.values())

        # Arités appelables de chaque entrée, sans celles qu'une surcharge rend ambiguës.
        def settle(entries):
            dup = cpp_ambiguities(entries)
            for e in entries:
                e["ar"] = [a for a in cpp_arities(e["params"]) if cpp_overload_key(e, a) not in dup]
        settle(self.functions)
        for t in self.types.values():
            if t["kind"] != "enum":
                settle(t["methods"])
                for c in t["ctors"]:
                    c["name"] = ""
                settle(t["ctors"])

    def ref_ok(self, r, ntparams, nmparams, depth=0):
        """Référence de type valide : scalaire, chaîne, ou composée de types retenus."""
        if depth > 16:
            return False
        if isinstance(r, str):
            return cpp_scalar(r) or r in ("string", "void")
        if not isinstance(r, list) or not r:
            return False
        tag = r[0]
        if tag == "cstr":
            return len(r) == 1
        if tag in ("cref", "ref", "rref", "ptr"):
            # Cible TRANSPORTABLE seulement : scalaire, objet ou paramètre de template, et chaîne
            # par référence. Un pointeur ou une référence vers un pointeur, une `char *`, une
            # chaîne par pointeur ou une énumération par pointeur (`Noeud **`, `int *&`,
            # `char **`, `std::string *`) n'a pas de codage : son bouchon ne compilait pas, et
            # le noteur entier avec lui.
            if len(r) != 2 or r[1] == "void" or not self.ref_ok(r[1], ntparams, nmparams, depth + 1):
                return False
            inner = r[1]
            if isinstance(inner, str):
                return cpp_scalar(inner) or (inner == "string" and tag != "ptr")
            if inner[0] == "tp":
                return True
            if inner[0] != "t":
                return False
            return tag != "ptr" or self.types[inner[1]]["kind"] != "enum"
        if tag == "cptr":
            return len(r) == 2 and isinstance(r[1], str) and cpp_scalar(r[1])
        if tag == "tp":
            return (len(r) == 3 and isinstance(r[2], int) and r[1] in (0, 1)
                    and 0 <= r[2] < (ntparams if r[1] == 0 and ntparams else nmparams or ntparams))
        if tag == "v":
            return len(r) == 2 and isinstance(r[1], int) and not isinstance(r[1], bool)
        if tag == "t":
            if len(r) != 3 or not isinstance(r[1], str) or r[1] not in self.types \
                    or not isinstance(r[2], list):
                return False
            target = self.types[r[1]]
            if len(r[2]) > len(target["tparams"]):
                return False
            # Argument manquant SANS défaut (nom injecté mal lu) : cpp_full_args le complétait
            # par None, et cpp_wire_name plantait le superviseur.
            if any(not (isinstance(p, list) and len(p) > 3 and p[3] is not None)
                   for p in (target["tparams"] or [])[len(r[2]):]):
                return False
            return all(self.ref_ok(a, ntparams, nmparams, depth + 1) for a in r[2])
        return False

    def params_ok(self, params, ntparams, nmparams=0):
        return isinstance(params, list) and all(
            isinstance(p, list) and len(p) == 2 and p[0] != "void"
            and self.ref_ok(p[0], ntparams, nmparams) for p in params)

    def entry_ok(self, e, ntparams, member):
        tps = e.get("tparams")
        if tps is None or not isinstance(tps, list) or not all(
                isinstance(p, list) and len(p) >= 2 and cpp_name_ok(p[1])
                and (p[0] == "type" or (p[0] == "value" and len(p) >= 3 and cpp_scalar(p[2])))
                for p in tps):
            return False
        nm = len(tps)
        if e.get("variadic"):
            return False
        # Défauts des paramètres de template d'une MÉTHODE ou d'une FONCTION LIBRE (recopiés dans
        # sa déclaration) : validés comme ceux des types — un entier normalisé ou un type retenu ;
        # un défaut écarté retire ceux qui le précèdent (en queue en C++). Sans eux, `template
        # <class T, class U = int> T id(T)` ne se déduisait pas au noteur.
        if nm and (not member or not ntparams):
            for k, p in enumerate(tps):
                d = p[3] if len(p) > 3 else None
                if d is None:
                    continue
                if p[0] == "value":
                    ok = (isinstance(d, list) and len(d) == 2 and d[0] == "v"
                          and isinstance(d[1], int) and not isinstance(d[1], bool))
                    if ok:
                        p[3] = d = ["v", cpp_norm_value(p[2], d[1])]
                else:
                    ok = (d != "void" and not (isinstance(d, list) and d and d[0] in ("v", "cstr", "cptr"))
                          and (self.ref_ok(d, 0, k) if member else self.ref_ok(d, k, 0)))
                if not ok:
                    p[3] = None
            # Défaut écrit mais non représentable : OPAQUE au bouchon (cpp_relay_template_head).
            # Pas de règle « défauts en queue » : elle vaut pour un template de CLASSE ; une
            # fonction ou une méthode peut avoir un défaut suivi d'un paramètre déduit
            # (`template <class C = std::less<int>, class T> bool lt(T, T)`).
        if e.get("conversion"):
            # Nom RECONSTRUIT d'après le type rendu (cpp_conversion_name), jamais recopié.
            if not member or nm or not self.ref_ok(e.get("ret"), ntparams, 0) or e.get("ret") == "void":
                return False
        elif not cpp_member_name_ok(e.get("name")):
            return False
        # Paramètres de template d'une méthode : relayés seulement hors template de classe.
        if member and nm and ntparams:
            return False
        if member or not nm:
            depth_ok = self.ref_ok(e.get("ret"), ntparams, nm) and self.params_ok(e.get("params"), ntparams, nm)
        else:
            depth_ok = self.ref_ok(e.get("ret"), nm, 0) and self.params_ok(e.get("params"), nm, 0)
        return depth_ok

    # ── noms ──
    def qual(self, usr):
        t = self.types[usr]
        parts = []
        cur = t
        while cur is not None:
            parts.insert(0, cur["name"])
            cur = self.types.get(cur.get("outer")) if cur.get("outer") else None
        return "::" + "::".join(t["ns"] + parts)

    def plain(self, usr):
        """Nom sur le fil (sans :: de tête)."""
        return self.qual(usr)[2:]


def cpp_spell(model, r, tnames):
    """Écriture C++ d'une référence de type, `tnames` : noms des paramètres du template."""
    if isinstance(r, str):
        return {"string": "std::string"}.get(r, r)
    tag = r[0]
    if tag == "cstr":
        return "const char *"
    if tag == "cref":
        return "const " + cpp_spell(model, r[1], tnames) + " &"
    if tag == "ref":
        return cpp_spell(model, r[1], tnames) + " &"
    if tag == "rref":
        return cpp_spell(model, r[1], tnames) + " &&"
    if tag == "ptr":
        return cpp_spell(model, r[1], tnames) + " *"
    if tag == "cptr":
        return "const " + cpp_spell(model, r[1], tnames) + " *"
    if tag == "tp":
        return tnames[r[2]]
    if tag == "v":
        return str(r[1])
    if tag == "t":
        name = model.qual(r[1])
        if model.types[r[1]]["tparams"]:
            return name + "<" + ", ".join(cpp_spell(model, a, tnames) for a in r[2]) + ">"
        return name
    raise ValueError(r)


def cpp_wire_name(model, r, targs=None):
    """Nom CANONIQUE d'un type sur le fil — le noteur le recalcule (moodit::nom<T>())."""
    if isinstance(r, str):
        return r
    tag = r[0]
    if tag == "tp":
        return cpp_wire_name(model, targs[r[2]], None)
    if tag == "v":
        return str(r[1])
    if tag == "ptr":
        return "ptr(" + cpp_wire_name(model, r[1], targs) + ")"
    if tag == "cptr":
        raise ValueError("pointeur const hors paramètre")
    if tag == "t":
        t = model.types[r[1]]
        name = model.plain(r[1])
        if t["tparams"]:
            args = list(r[2])
            # Arguments par défaut du template.
            for k in range(len(args), len(t["tparams"])):
                # Index 3 (le défaut), pas le dernier : tparams_of ajoute `written` en 5e.
                d = t["tparams"][k][3] if len(t["tparams"][k]) > 3 else None
                if d is None:
                    raise ValueError("argument manquant")
                args.append(cpp_subst(d, args))
            return name + "<" + ",".join(cpp_wire_name(model, a, targs) for a in args) + ">"
        return name
    raise ValueError(r)


def cpp_subst(r, targs):
    if isinstance(r, str) or targs is None:
        return r
    if r[0] == "tp":
        return targs[r[2]]
    if r[0] in ("cref", "ref", "rref", "ptr", "cptr"):
        return [r[0], cpp_subst(r[1], targs)]
    if r[0] == "t":
        return ["t", r[1], [cpp_subst(a, targs) for a in r[2]]]
    return r


def cpp_arities(params, ambiguous=()):
    """Arités appelables : la complète, puis chaque arité réduite par un défaut de queue — sauf
    celles qu'une autre surcharge rend AMBIGUËS (`ambiguous`, cf. CppModel.ambiguities)."""
    out = [len(params)]
    n = len(params)
    while n > 0 and params[n - 1][1]:
        n -= 1
        out.append(n)
    return [a for a in out if (a, repr([p[0] for p in params[:a]])) not in ambiguous]


def cpp_overload_key(e, a):
    """Clé d'une surcharge appelable à l'arité `a`. La qualification `const` d'une méthode non
    statique en fait partie : `int &operator[](int)` et `int operator[](int) const` (ou
    `P &get()` / `const P &get() const`) ne sont PAS ambiguës — le vrai C++ choisit selon l'objet.
    Fusionnées, la paire n'avait plus de bouchon du tout (« le harnais ne compile pas »)."""
    return (e["name"], tuple(e.get("ns", ())), e.get("static", False),
            bool(e.get("const")) and not e.get("static", False), a,
            repr([p[0] for p in e["params"][:a]]))


def cpp_ambiguities(entries):
    """(arité, préfixe des types) appelables par DEUX surcharges d'un même nom : l'appel serait
    ambigu (erreur de compilation du programme direct comme du serveur)."""
    seen, dup = {}, set()
    for e in entries:
        n = len(e["params"])
        cands = [n]
        while n > 0 and e["params"][n - 1][1]:
            n -= 1
            cands.append(n)
        for a in cands:
            key = cpp_overload_key(e, a)
            if key in seen and seen[key] is not e:
                dup.add(key)
            seen[key] = e
    return dup


def cpp_aggregate_field_ok(r):
    """Champ qu'un constructeur d'agrégat peut transmettre : valeur scalaire, chaîne, objet, ou
    pointeur/référence vers un objet — pas un pointeur vers un scalaire (`int *p`), qui n'a pas
    de forme au fil (le bouchon d'agrégat ne compilait pas). FONCTION PURE (testée)."""
    if isinstance(r, str):
        return r != "void"
    if r[0] in ("cstr", "t", "tp", "v"):
        return True
    return cpp_object_ref(r) is not None


def cpp_subobject(model, r):
    """Champ par VALEUR d'un type objet soumis (pas une énumération) : sous-objet relayé par
    poignée. FONCTION PURE (testée). Un champ énuméré est une valeur, lue et écrite (Champ)."""
    o = cpp_object_ref(r)
    return bool(o) and o[0] == "val" and not (o[1][0] == "t" and model.types[o[1][1]]["kind"] == "enum")


def cpp_object_ref(r):
    """(mode, type objet) d'un paramètre ou retour, mode in val/cref/ref/ptr, sinon None."""
    if isinstance(r, str):
        return None
    if r[0] == "t":
        return ("val", r)
    if r[0] in ("cref", "ref", "rref", "ptr") and not isinstance(r[1], str) and r[1][0] in ("t", "tp"):
        return (r[0], r[1])
    if r[0] == "tp":
        return ("val", r)
    return None


# ───────────────────────── Runtime du NOTEUR (C++) ─────────────────────────
CPP_GRADER_RUNTIME = r'''
namespace moodit {
struct Rien {};
// Base des bouchons dans un espace SANS fonction : `moodit` n'est pas associé par ADL aux types
// soumis — `code(d)` (D dérivé de B, `int code(const B &)`) trouvait l'encodeur du runtime, exact,
// et le noteur ne compilait pas pour une réponse juste. À l'inverse, l'espace GLOBAL (celui des
// types soumis) est associé aux appels internes : l'encodeur s'appelle `moodit_code` (aucun nom
// soumis ne commence par `moodit`, cpp_name_ok) et `appel` est qualifié — un `code(const B &)`
// soumis était choisi par le runtime pour encoder un B (récursion, plantage).
namespace base {
// Aussi les enveloppes d'argument et de champ : un appel du harnais `deballe(p.v)` n'associe
// plus `moodit` par ADL (l'aide du runtime, exacte, battait le bouchon soumis).
struct Objet;
template <class T> struct Ref;
template <class T> struct Tab;
template <class U> struct Champ;
template <class T> struct ChampStatique;
}
using base::Objet;
using base::Ref;
using base::Tab;
using base::Champ;
using base::ChampStatique;
// Exception du code soumis d'un type que le noteur ne connaît pas (`throw 4.5;`, type local) :
// attrapée par `catch (...)` seulement, comme dans le programme direct.
struct Inconnue {};
// Verdict rendu : les destructeurs qui tournent APRÈS (objets statiques du harnais, cache) ne
// relaient plus rien — le serveur n'a plus à répondre.
static bool &fini() { static bool f = false; return f; }
[[noreturn]] void lance(const std::string &dyn, long h);
static std::unordered_map<long, Objet *> &cache() { static std::unordered_map<long, Objet *> c; return c; }
static void identifiant(char *sortie);
static std::string hexe(const std::string &s) {
    static const char *chiffres = "0123456789abcdef";
    std::string r = "H";
    for (unsigned char c : s) { r += chiffres[c >> 4]; r += chiffres[c & 15]; }
    return r;
}
static std::string dehexe(const char *t) {
    std::string r;
    if (!t || *t != 'H') { return r; }
    for (t++; t[0] && t[1]; t += 2) {
        auto v = [](char c) { return c <= '9' ? c - '0' : c - 'a' + 10; };
        r += (char) (v(t[0]) * 16 + v(t[1]));
    }
    return r;
}
// Requête : id|op|champs… ; réponse lue sur le canal (moodit_attend), valeur après « ok| ».
static std::unordered_map<std::string, std::string> &retours() {
    static std::unordered_map<std::string, std::string> r;
    return r;
}
// Champs liés à une référence du harnais (`int &r = p.x;`, `echange(p.x, p.y)`) : leur copie
// locale est réécrite au serveur, si elle a changé, avant chaque requête (Champ::operator T &).
static std::unordered_map<const void *, void (*)(const void *)> &attente() {
    static std::unordered_map<const void *, void (*)(const void *)> a;
    return a;
}
static void vide() {
    static bool en_cours = false;
    if (en_cours || fini() || attente().empty()) { return; }
    en_cours = true;
    const auto copie = attente();
    for (const auto &e : copie) { e.second(e.first); }
    en_cours = false;
}
static std::string requete(const std::string &corps) {
    vide();
    char id[40];
    identifiant(id);
    std::string r = std::string(id) + "|" + corps;
    moodit_envoie(r.c_str());
    // Lignes `wb|<argument>|<indice>|<valeur>` AVANT la réponse : nouvelles valeurs des
    // arguments passés par référence ou par pointeur vers un scalaire (appel les réécrit).
    retours().clear();
    std::string r2;
    for (;;) {
        const char *v = moodit_attend(id);
        r2 = v ? std::string(v) : std::string();
        while (!r2.empty() && (r2.back() == '\n' || r2.back() == '\r')) { r2.pop_back(); }
        if (r2.compare(0, 3, "wb|") != 0) { break; }
        const auto b1 = r2.find('|', 3);
        const auto b2 = b1 == std::string::npos ? b1 : r2.find('|', b1 + 1);
        if (b2 == std::string::npos) { break; }
        retours()[r2.substr(3, b2 - 3)] = r2.substr(b2 + 1);
    }
    if (r2.compare(0, 3, "ok|") == 0) { return r2.substr(3); }
    // Exception levée par le code soumis : relancée ICI, du même type, pour le harnais.
    if (r2.compare(0, 4, "exc|") == 0 && r2.size() >= 6) {
        const char genre = r2[4];
        const std::string reste = r2.size() > 6 ? r2.substr(6) : std::string();
        if (genre == 'o') {
            const auto deux = reste.find(':');
            lance(deux == std::string::npos ? "" : reste.substr(deux + 1), std::stol(reste));
        }
        if (genre == 'i') { throw (int) std::stol(reste); }
        if (genre == 'c') { throw (new std::string(dehexe(reste.c_str())))->c_str(); }
        if (genre == 's') {
            const auto bar = reste.find('|');
            const std::string type = reste.substr(0, bar);
            const std::string quoi = bar == std::string::npos ? "" : dehexe(reste.c_str() + bar + 1);
            if (type == "out_of_range") { throw std::out_of_range(quoi); }
            if (type == "invalid_argument") { throw std::invalid_argument(quoi); }
            if (type == "length_error") { throw std::length_error(quoi); }
            if (type == "domain_error") { throw std::domain_error(quoi); }
            if (type == "range_error") { throw std::range_error(quoi); }
            if (type == "overflow_error") { throw std::overflow_error(quoi); }
            if (type == "underflow_error") { throw std::underflow_error(quoi); }
            if (type == "logic_error") { throw std::logic_error(quoi); }
            if (type == "runtime_error") { throw std::runtime_error(quoi); }
            throw std::runtime_error(quoi);
        }
        throw Inconnue{};
    }
    // Aucun aiguillage au serveur (instanciation de template que la découverte n'a pas vue) :
    // la plateforme, pas le code soumis — texte hors STUDENT_ENDED_MARKS, un chemin direct
    // sans verdict donne alors une relecture, pas le 0 d'un code soumis mort.
    if (r2 == "err|inconnu") { fprintf(stderr, "[MOODIT] appel sans aiguillage au serveur\n"); exit(3); }
    fprintf(stderr, "[MOODIT] appel refuse par le code soumis\n");
    exit(3);
}
struct base::Objet {
    long moodit_h = 0;
    bool moodit_proprio = true;
    Objet() {}
    explicit Objet(long h) : moodit_h(h) { cache()[h] = this; }
    Objet(const Objet &) = delete;
    Objet &operator=(const Objet &) { return *this; }
    virtual ~Objet() {
        if (moodit_h && !fini()) {
            cache().erase(moodit_h);
            if (moodit_proprio) { requete("del|" + std::to_string(moodit_h)); }
        }
    }
};
// Encodage d'un argument selon son type statique.
template <class T> struct Code;
#define MOODIT_ENTIER(T) template <> struct Code<T> { static std::string de(T v) { return std::to_string((long long) v); } };
MOODIT_ENTIER(int) MOODIT_ENTIER(long) MOODIT_ENTIER(long long) MOODIT_ENTIER(short)
MOODIT_ENTIER(unsigned int) MOODIT_ENTIER(unsigned long) MOODIT_ENTIER(unsigned short)
MOODIT_ENTIER(bool) MOODIT_ENTIER(char) MOODIT_ENTIER(signed char) MOODIT_ENTIER(unsigned char)
template <> struct Code<unsigned long long> { static std::string de(unsigned long long v) { return std::to_string(v); } };
static std::string flottant(long double v) { char b[64]; snprintf(b, sizeof b, "%La", v); return b; }
template <> struct Code<double> { static std::string de(double v) { return flottant(v); } };
template <> struct Code<float> { static std::string de(float v) { return flottant(v); } };
template <> struct Code<long double> { static std::string de(long double v) { return flottant(v); } };
template <> struct Code<std::string> { static std::string de(const std::string &v) { return hexe(v); } };
template <> struct Code<const char *> { static std::string de(const char *v) { return v ? hexe(v) : "N"; } };
template <class T> struct Code {
    static std::string de(const T &v) {
        if constexpr (std::is_enum_v<T>) { return std::to_string((long long) v); }
        else if constexpr (std::is_pointer_v<T>) { return v ? std::to_string(static_cast<const Objet *>(v)->moodit_h) : "N"; }
        else { return std::to_string(static_cast<const Objet &>(v).moodit_h); }
    }
};
template <class T> std::string moodit_code(const T &v) { return Code<std::decay_t<T>>::de(v); }
static std::string moodit_code(const char *v) { return Code<const char *>::de(v); }
// Argument par RÉFÉRENCE vers un scalaire ou une chaîne (`int &a`) : la valeur part, la
// nouvelle valeur revient (ligne wb) et est réécrite dans la variable du harnais.
template <class T> struct base::Ref { T *p; };
template <class T> std::string moodit_code(const Ref<T> &r) { return moodit_code(*r.p); }
// Référence vers un PARAMÈTRE DE TEMPLATE (`T &x`) : un scalaire, un énuméré ou une chaîne part
// en Ref (le serveur, qui substitue `T`, renvoie sa nouvelle valeur), un objet passe tel quel
// (poignée). Un champ de bouchon n'arrive pas ici : moodit::deballe l'a lié à sa copie.
template <class T> decltype(auto) par_ref(T &a) {
    if constexpr (!std::is_const_v<T> && (std::is_arithmetic_v<T> || std::is_enum_v<T>
                                          || std::is_same_v<T, std::string>)) {
        return Ref<T>{&a};
    }
    else { return (a); }
}
// Argument POINTEUR vers un scalaire (`int *t`, `const int *t`, `int t[]`) : le tableau du
// harnais part ENTIER quand sa taille est connue (`int t[4]` passé tel quel), un seul élément
// sinon (pointeur : `&q`, `v.data()`). Les éléments non const reviennent réécrits. Un seul
// élément pour un tableau plus grand est inexact : les réussites sont contre-vérifiées
// (run_c_rpc, ExitState.verify_pass), et un échec l'est toujours.
template <class T> struct base::Tab {
    T *p = nullptr; long n = 0;
    Tab(std::nullptr_t) {}
    template <class U, std::size_t N> requires std::is_convertible_v<U *, T *>
    Tab(U (&a)[N]) : p(a), n((long) N) {}
    template <class P> requires (std::is_pointer_v<P> && std::is_convertible_v<P, T *>)
    Tab(P q) : p(q), n(q ? 1 : 0) {}
    operator T *() const { return p; }
};
template <class T> std::string moodit_code(const Tab<T> &t) {
    if (!t.p) { return "N"; }
    std::string s = "V" + std::to_string(t.n);
    for (long i = 0; i < t.n; i++) { s += "," + moodit_code(t.p[i]); }
    return s;
}
template <class T> T *pour(long h, const std::string &dyn);
// Décodage d'une valeur de retour.
template <class R> struct Lit {
    static R de(const std::string &v) {
        if constexpr (std::is_void_v<R>) { return; }
        else if constexpr (std::is_same_v<R, bool>) { return v == "1"; }
        else if constexpr (std::is_enum_v<R>) { return (R) std::stoll(v); }
        else if constexpr (std::is_floating_point_v<R>) { return (R) strtold(v.c_str(), nullptr); }
        else if constexpr (std::is_integral_v<R> && std::is_unsigned_v<R>) { return (R) std::stoull(v); }
        else if constexpr (std::is_integral_v<R>) { return (R) std::stoll(v); }
        else if constexpr (std::is_same_v<R, std::string>) { return dehexe(v.c_str()); }
        else if constexpr (std::is_same_v<R, const char *>) {
            if (v == "N") { return nullptr; }
            std::string *s = new std::string(dehexe(v.c_str()));
            return s->c_str();
        } else if constexpr (std::is_pointer_v<R> && (std::is_arithmetic_v<std::remove_cv_t<std::remove_pointer_t<R>>>
                                                        || std::is_same_v<std::remove_cv_t<std::remove_pointer_t<R>>, std::string>)) {
            // Pointeur vers un scalaire rendu : une COPIE de la valeur pointée (l'adresse du
            // serveur n'a pas de sens ici ; réussites contre-vérifiées).
            using T = std::remove_cv_t<std::remove_pointer_t<R>>;
            if (v == "N") { return nullptr; }
            return new T(Lit<T>::de(v));
        } else if constexpr (std::is_lvalue_reference_v<R> && (std::is_arithmetic_v<std::remove_cv_t<std::remove_reference_t<R>>>
                                                               || std::is_same_v<std::remove_cv_t<std::remove_reference_t<R>>, std::string>)) {
            using T = std::remove_cv_t<std::remove_reference_t<R>>;
            return *new T(Lit<T>::de(v));
        } else if constexpr (std::is_pointer_v<R>) {
            using T = std::remove_cv_t<std::remove_pointer_t<R>>;
            if (v == "N") { return nullptr; }
            auto deux = v.find(':');
            return pour<T>(std::stol(v.substr(0, deux)), deux == std::string::npos ? "" : v.substr(deux + 1));
        } else if constexpr (std::is_lvalue_reference_v<R>) {
            using T = std::remove_cv_t<std::remove_reference_t<R>>;
            auto deux = v.find(':');
            return *pour<T>(std::stol(v.substr(0, deux)), deux == std::string::npos ? "" : v.substr(deux + 1));
        } else {
            // Objet PAR VALEUR : un nouvel objet du serveur, possédé par ce bouchon.
            return R(Rien{}, std::stol(v.substr(0, v.find(':'))));
        }
    }
};
template <class T> void reecrit(const T &, int) {}
template <class T> void reecrit(const Ref<T> &r, int k) {
    auto i = retours().find(std::to_string(k) + "|0");
    if (i != retours().end()) { *r.p = Lit<T>::de(i->second); }
}
template <class T> void reecrit(const Tab<T> &t, int k) {
    if constexpr (!std::is_const_v<T>) {
        for (long j = 0; j < t.n; j++) {
            auto i = retours().find(std::to_string(k) + "|" + std::to_string(j));
            if (i != retours().end()) { t.p[j] = Lit<T>::de(i->second); }
        }
    }
}
// Encodeur d'un champ, défini plus bas : déclaré ici, l'ADL ne le trouve plus (Champ est dans
// `moodit::base`).
template <class T> std::string moodit_code(const Champ<T> &c);
template <class R, class... A>
R appel(const std::string &op, const std::string &ty, int membre, int arite, long soi, const A &...a) {
    std::string corps = op + "|" + ty + "|" + std::to_string(membre) + "|" + std::to_string(arite)
        + "|" + std::to_string(soi);
    ((corps += "|" + moodit_code(a)), ...);
    const std::string rep = requete(corps);
    int k = 0;
    (::moodit::reecrit(a, k++), ...);
    (void) k;
    return Lit<R>::de(rep);
}
static long nouveau(const std::string &corps) { return std::stol(requete(corps)); }
Objet *fabrique(const std::string &dyn, long h);
template <class T> T *pour(long h, const std::string &dyn) {
    auto i = cache().find(h);
    if (i != cache().end()) {
        T *t = dynamic_cast<T *>(i->second);
        if (t) { return t; }
    }
    Objet *o = fabrique(dyn, h);
    if (o) {
        T *t = dynamic_cast<T *>(o);
        if (t) { return t; }
        o->moodit_proprio = false; o->moodit_h = 0; delete o;
    }
    return T::moodit_cree(h);
}
// Nom canonique d'un type sur le fil.
// Type sans nom au fil (type de la bibliothèque standard en argument explicite, `lt<std::less<int>>`)
// : un nom qu'aucun aiguillage ne porte — le noteur compile, l'appel part sans aiguillage.
template <class T> struct Nom {
    static std::string de() {
        if constexpr (requires { std::remove_pointer_t<T>::moodit_nom(); }) { return std::remove_pointer_t<T>::moodit_nom(); }
        else { return "?autre"; }
    }
};
#define MOODIT_NOM(T, N) template <> struct Nom<T> { static std::string de() { return N; } };
MOODIT_NOM(int, "int") MOODIT_NOM(long, "long") MOODIT_NOM(long long, "long long")
MOODIT_NOM(short, "short") MOODIT_NOM(unsigned int, "unsigned int") MOODIT_NOM(unsigned long, "unsigned long")
MOODIT_NOM(unsigned long long, "unsigned long long") MOODIT_NOM(unsigned short, "unsigned short")
MOODIT_NOM(double, "double") MOODIT_NOM(float, "float") MOODIT_NOM(long double, "long double")
MOODIT_NOM(bool, "bool") MOODIT_NOM(char, "char") MOODIT_NOM(signed char, "signed char")
MOODIT_NOM(unsigned char, "unsigned char") MOODIT_NOM(std::string, "string")
template <class T> struct Nom<T *> { static std::string de() { return "ptr(" + Nom<T>::de() + ")"; } };
// Chaîne C : nom propre (le serveur n'en sert pas d'instanciation : sans aiguillage, contre-vérifié)
// — sinon `Nom<const char>` cherchait un moodit_nom et le noteur ne compilait pas.
MOODIT_NOM(const char *, "cstr")
// Défaut opaque d'un paramètre de template (cpp_relay_template_head) : nommé, jamais servi.
struct DefautOpaque {};
MOODIT_NOM(DefautOpaque, "?opaque")
// Tableau (`const T &` lié à un littéral : T = char[2]) : idem, nommé sans aiguillage.
template <class U, unsigned long N> struct Nom<U[N]> { static std::string de() { return "tab(" + Nom<std::remove_cv_t<U>>::de() + ")"; } };
// Champ d'un bouchon passé à une méthode template (`c.g(p.v)`, T = Champ<int>) : nommé par sa valeur.
template <class U> struct Nom<Champ<U>> { static std::string de() { return Nom<U>::de(); } };
// Les énumérations du code soumis ont leur spécialisation (cpp_enum_names), après les bouchons.
template <class T> std::string nom() { return Nom<std::remove_cvref_t<T>>::de(); }
template <auto V> std::string nom_v() {
    // Non signé (`unsigned long long N = 0xFFFFFFFFFFFFFFFF`) : sa valeur, pas -1 — le serveur
    // la nomme comme Python (cpp_wire_name).
    // (sans <type_traits> : `T(-1) > T(0)` n'est vrai que pour un entier non signé)
    if constexpr (decltype(V)(-1) > decltype(V)(0)) return std::to_string((unsigned long long) V);
    else return std::to_string((long long) V);
}
// Champ public : lu et écrit sur le serveur à chaque accès.
template <class T> struct base::Champ {
    const Objet *proprio; std::string (*classe)(); int membre;
    T copie{}, vu{};  // operator T & : copie liée par le harnais, et sa dernière valeur connue
    Champ(const Objet *o, std::string (*c)(), int m) : proprio(o), classe(c), membre(m) {}
    Champ(const Champ &) = delete;
    ~Champ() { attente().erase(this); }
    T lire() const { return ::moodit::appel<T>("get", classe(), membre, 0, proprio->moodit_h); }
    operator T() const { return lire(); }
    // Champ d'un objet CONST passé à un `T &` (T = const int) : une lvalue const, lue au serveur.
    mutable T lu{};
    const T &lie() const { lu = lire(); return lu; }
    // Référence NON CONSTANTE (`int &r = p.x;`, argument `int &`) : vers une copie locale, lue
    // au serveur, réécrite (vide) avant la requête suivante si le harnais l'a changée.
    operator T &() {
        copie = lire(); vu = copie;
        attente()[this] = &Champ::reecris;
        return copie;
    }
    static void reecris(const void *p) {
        Champ *c = (Champ *) p;
        if (memcmp(&c->copie, &c->vu, sizeof(T)) != 0) {
            c->vu = c->copie;
            ::moodit::appel<void>("set", c->classe(), c->membre, 1, c->proprio->moodit_h, c->copie);
        }
    }
    Champ &operator=(const T &v) { ::moodit::appel<void>("set", classe(), membre, 1, proprio->moodit_h, v); return *this; }
    Champ &operator=(const Champ &o) { return *this = o.lire(); }
    template <class U> Champ &operator+=(const U &v) { return *this = lire() + v; }
    template <class U> Champ &operator-=(const U &v) { return *this = lire() - v; }
    template <class U> Champ &operator*=(const U &v) { return *this = lire() * v; }
    template <class U> Champ &operator/=(const U &v) { return *this = lire() / v; }
    T operator++(int) { T a = lire(); *this = a + 1; return a; }
    T operator--(int) { T a = lire(); *this = a - 1; return a; }
    Champ &operator++() { return *this = lire() + 1; }
    Champ &operator--() { return *this = lire() - 1; }
    T operator->() const requires std::is_pointer_v<T> { return lire(); }
};
// Champ CHAÎNE : les opérateurs de std::string sont des templates, que la conversion de Champ ne
// déclenche pas (`o.nom == "Ada"`, `o.nom + "!"`, `o.nom.size()` ne compilaient pas). Mêmes
// opérations, non templates, sur la valeur lue au serveur.
template <> struct base::Champ<std::string> {
    const Objet *proprio; std::string (*classe)(); int membre;
    mutable std::string tampon;  // c_str() / data() : pointeur valide jusqu'à la lecture suivante
    std::string copie, vu;       // operator std::string & (cf. Champ<T>)
    Champ(const Objet *o, std::string (*c)(), int m) : proprio(o), classe(c), membre(m) {}
    Champ(const Champ &) = delete;
    ~Champ() { attente().erase(this); }
    std::string v() const { return ::moodit::appel<std::string>("get", classe(), membre, 0, proprio->moodit_h); }
    operator std::string() const { return v(); }
    mutable std::string lu;
    const std::string &lie() const { lu = v(); return lu; }
    operator std::string &() {
        copie = v(); vu = copie;
        attente()[this] = &Champ::reecris;
        return copie;
    }
    static void reecris(const void *p) {
        Champ *c = (Champ *) p;
        if (c->copie != c->vu) {
            c->vu = c->copie;
            ::moodit::appel<void>("set", c->classe(), c->membre, 1, c->proprio->moodit_h, c->copie);
        }
    }
    Champ &operator=(const std::string &x) { ::moodit::appel<void>("set", classe(), membre, 1, proprio->moodit_h, x); return *this; }
    Champ &operator=(const char *x) { return *this = std::string(x); }
    Champ &operator=(char c) { return *this = std::string(1, c); }
    Champ &operator=(const Champ &o) { return *this = o.v(); }
    Champ &operator+=(const std::string &x) { return *this = v() + x; }
    Champ &operator+=(const char *x) { return *this = v() + x; }
    Champ &operator+=(char c) { return *this = v() + c; }
    std::size_t size() const { return v().size(); }
    std::size_t length() const { return v().size(); }
    bool empty() const { return v().empty(); }
    char operator[](std::size_t i) const { return v()[i]; }
    char at(std::size_t i) const { return v().at(i); }
    char front() const { return v().front(); }
    char back() const { return v().back(); }
    const char *c_str() const { tampon = v(); return tampon.c_str(); }
    const char *data() const { return c_str(); }
    std::string substr(std::size_t p = 0, std::size_t n = std::string::npos) const { return v().substr(p, n); }
    std::size_t find(const std::string &x, std::size_t p = 0) const { return v().find(x, p); }
    std::size_t find(char c, std::size_t p = 0) const { return v().find(c, p); }
    int compare(const std::string &x) const { return v().compare(x); }
#define MOODIT_CMP(OP) \
    friend bool operator OP(const Champ &a, const Champ &b) { return a.v() OP b.v(); } \
    friend bool operator OP(const Champ &a, const std::string &b) { return a.v() OP b; } \
    friend bool operator OP(const std::string &a, const Champ &b) { return a OP b.v(); } \
    friend bool operator OP(const Champ &a, const char *b) { return a.v() OP b; } \
    friend bool operator OP(const char *a, const Champ &b) { return a OP b.v(); }
    MOODIT_CMP(==) MOODIT_CMP(!=) MOODIT_CMP(<) MOODIT_CMP(>) MOODIT_CMP(<=) MOODIT_CMP(>=)
#undef MOODIT_CMP
    friend std::string operator+(const Champ &a, const Champ &b) { return a.v() + b.v(); }
    friend std::string operator+(const Champ &a, const std::string &b) { return a.v() + b; }
    friend std::string operator+(const std::string &a, const Champ &b) { return a + b.v(); }
    friend std::string operator+(const Champ &a, const char *b) { return a.v() + b; }
    friend std::string operator+(const char *a, const Champ &b) { return a + b.v(); }
    friend std::string operator+(const Champ &a, char b) { return a.v() + b; }
    friend std::string operator+(char a, const Champ &b) { return a + b.v(); }
    template <class O> friend O &operator<<(O &o, const Champ &c) { return o << c.v(); }
};
template <class T> std::string moodit_code(const Champ<T> &c) { return moodit_code((T) c); }
// Champ de bouchon passé à un relais TEMPLATE (`plus_grand(p.x, p.y)`, `c.g(p.v)`, `inc(p.v)`) :
// `T` déduit à Champ<int> ne compilait pas (copie supprimée pour `T x`, Lit<Champ> pour un
// retour `T`), et l'écriture d'un `T &` se perdait. Les relais templates excluent Champ de leur
// déduction (cpp_relay_requires) ; un relais de transfert (cpp_champ_forwarders) déballe chaque
// champ — sa copie liée (operator T &, réécrite au serveur avant la requête suivante) s'il est
// modifiable, sa valeur sinon — et rappelle le relais, qui voit `int` comme avec une variable.
template <class T> struct est_champ : std::false_type {};
template <class U> struct est_champ<Champ<U>> : std::true_type { using type = U; };
template <class T> inline constexpr bool est_champ_v = est_champ<std::remove_cvref_t<T>>::value;
template <class... A> inline constexpr bool champ_parmi = (est_champ_v<A> || ...);
template <class T> decltype(auto) deballe(T &&a) {
    if constexpr (!est_champ_v<T>) { return static_cast<T &&>(a); }
    else {
        using U = typename est_champ<std::remove_cvref_t<T>>::type;
        if constexpr (std::is_const_v<std::remove_reference_t<T>>) { return a.lie(); }
        else { return static_cast<U &>(a); }
    }
}
template <class T> struct base::ChampStatique {
    std::string (*classe)(); int membre;
    operator T() const { return ::moodit::appel<T>("sget", classe(), membre, 0, 0); }
    ChampStatique &operator=(const T &v) { ::moodit::appel<void>("sset", classe(), membre, 1, 0, v); return *this; }
};
template <class T> T &sous_objet(const Objet *o, std::string (*c)(), int m) {
    T *t = ::moodit::appel<T *>("sub", c(), m, 0, o->moodit_h);
    t->moodit_proprio = false;  // sous-objet : détruit avec son englobant, jamais seul
    return *t;
}
// Champ dont le type est un paramètre de template : sous-objet (référence) pour un type soumis,
// mandataire lu et écrit sur le serveur pour un scalaire, une chaîne ou un pointeur.
template <class T> using ChampDe = std::conditional_t<std::is_base_of_v<Objet, T>, T &, Champ<T>>;
template <class T> ChampDe<T> champ(const Objet *o, std::string (*c)(), int m) {
    if constexpr (std::is_base_of_v<Objet, T>) { return sous_objet<T>(o, c, m); }
    else { return Champ<T>(o, c, m); }
}
}
'''


def cpp_tnames(t):
    return [p[1] for p in t["tparams"]]


def cpp_template_head(t, with_defaults=False):
    if not t["tparams"]:
        return ""
    parts = []
    for p in t["tparams"]:
        if p[0] == "type":
            s = "class " + p[1]
        else:
            s = p[2] + " " + p[1]
        parts.append(s)
    return "template <" + ", ".join(parts) + "> "


def cpp_self_spell(model, t):
    name = model.qual(t["usr"])
    if t["tparams"]:
        return name + "<" + ", ".join(cpp_tnames(t)) + ">"
    return name


def cpp_bases_order(model):
    """Types (non enum) dans un ordre où chaque base et chaque englobant précède."""
    order, state = [], {}

    def visit(usr):
        if state.get(usr) == 2:
            return
        if state.get(usr) == 1:
            raise ValueError("cycle")
        state[usr] = 1
        t = model.types[usr]
        if t["outer"] and t["outer"] in model.types:
            visit(t["outer"])
        for b, _a, _v in t.get("bases_all", []):
            visit(b[1])
        state[usr] = 2
        order.append(usr)
    for usr, t in model.types.items():
        if t["kind"] != "enum":
            visit(usr)
    return order


def cpp_is_abstract(t):
    return t["abstract"]


def cpp_scalar_target(r):
    """(mode, scalaire) d'un paramètre par référence (`ref`) ou pointeur (`ptr`, `cptr`) vers un
    scalaire ou une chaîne (référence seulement), sinon None. FONCTION PURE (testée)."""
    if isinstance(r, str) or len(r) != 2 or not isinstance(r[1], str):
        return None
    if r[0] == "ref" and (cpp_scalar(r[1]) or r[1] == "string"):
        return ("ref", r[1])
    if r[0] in ("ptr", "cptr") and cpp_scalar(r[1]):
        return (r[0], r[1])
    return None


def cpp_inexact_relays(model, harness):
    """Entrées que le harnais nomme dont le relais n'est pas exact : pointeur vers un scalaire en
    paramètre (un seul élément sans taille connue) ou en retour (copie), référence vers un
    scalaire rendue (écriture à travers perdue). FONCTION PURE (testée).

    Aussi : deux références vers un scalaire ou une chaîne dont une non const (le serveur en fait
    deux variables : `echange(x, x)` n'y est plus un alias), une référence CONST rendue (le
    noteur garde une copie figée), une référence non const en paramètre quand le harnais attrape
    une exception (l'écriture faite avant le `throw` ne revient pas).

    Aussi : un OBJET passé par valeur (classe soumise ou paramètre de template) : le bouchon le
    copie (constructeur de copie relayé au serveur), puis le serveur le copie encore vers la vraie
    fonction — deux copies au lieu d'une (aucune pour un temporaire). Une copie qui croise les
    champs se compensait : un code faux réussissait."""
    catches = harness_catches(harness, "cpp")

    def inexact(entry):
        refs = [p[0] for p in entry.get("params", [])] + [entry.get("ret")]
        if any(isinstance(r, list) and len(r) >= 2 and (r[0] == "tp" or (
                r[0] == "t" and model.types.get(r[1], {}).get("kind") != "enum"))
               for r in refs[:-1]):
            return True
        # Pointeur vers un OBJET en paramètre : le serveur ne reçoit qu'un objet (`total(t, 3)`
        # sur un tableau `P t[3]` lisait au-delà).
        if any(isinstance(r, list) and len(r) == 2 and r[0] in ("ptr", "cptr")
               and isinstance(r[1], list) and len(r[1]) >= 2 and r[1][0] == "t"
               and model.types.get(r[1][1], {}).get("kind") != "enum" for r in refs[:-1]):
            return True
        scalar_refs = [r[0] for r in refs[:-1] if isinstance(r, list) and len(r) == 2
                       and isinstance(r[1], str) and r[0] in ("ref", "cref")]
        if len(scalar_refs) >= 2 and "ref" in scalar_refs:
            return True
        if catches and "ref" in scalar_refs:
            return True
        return any(r is not None and not isinstance(r, str) and len(r) == 2 and (
            (isinstance(r[1], str) and (r[0] in ("ptr", "cptr") or (
                r[0] in ("ref", "cref") and r is entry.get("ret"))))
            # Référence NON CONSTANTE vers une enum, ou vers un paramètre de template (scalaire
            # une fois instancié) : l'argument n'est pas réécrit chez le harnais (moodit::Ref
            # ne vise qu'un scalaire nommé) — une écriture perdue ferait passer un code faux.
            # `T &&` aussi : une lvalue du harnais (variable, champ) y est relayée comme une
            # valeur temporaire, l'écriture à travers perdue.
            or (r[0] in ("ref", "ptr", "rref") and isinstance(r[1], list) and (
                r[1][0] == "tp" or (r[1][0] == "t" and model.types[r[1][1]]["kind"] == "enum"))))
            for r in refs)
    entries = [(f["name"], f) for f in model.functions]
    for t in model.types.values():
        if t["kind"] != "enum":
            entries += [(m["name"], m) for m in t["methods"]] + [(t["name"], c) for c in t["ctors"]]
    # Opérateur : le harnais ne le NOMME pas (`a == b`) — toujours compté.
    return sorted({name for name, e in entries if inexact(e) and (
        name.startswith("operator") or harness_mentions(harness, name))})


def cpp_param_spell(model, r, tnames):
    """Type d'un paramètre de BOUCHON : un pointeur vers un scalaire devient moodit::Tab, qui
    capture la taille d'un tableau du harnais."""
    target = cpp_scalar_target(r)
    if target and target[0] in ("ptr", "cptr"):
        return "::moodit::Tab<%s%s>" % ("const " if target[0] == "cptr" else "",
                                        cpp_spell(model, target[1], tnames))
    return cpp_spell(model, r, tnames)


def cpp_params_decl(model, params, n, tnames):
    return ", ".join("%s a%d" % (cpp_param_spell(model, params[i][0], tnames), i) for i in range(n))


def cpp_args_list(model, params, n, tnames):
    """Arguments passés à moodit::appel : une référence vers un scalaire part en moodit::Ref, que
    l'appel réécrit au retour."""
    out = []
    for i in range(n):
        target = cpp_scalar_target(params[i][0])
        p = params[i][0]
        if target and target[0] == "ref":
            out.append(", ::moodit::Ref<%s>{&a%d}" % (cpp_spell(model, target[1], tnames), i))
        elif (not isinstance(p, str) and p[0] == "ref" and not isinstance(p[1], str)
              and p[1][0] == "t" and model.types.get(p[1][1], {}).get("kind") == "enum"):
            # `E &` : la nouvelle valeur revient (ligne wb du serveur), comme un scalaire.
            out.append(", ::moodit::Ref<%s>{&a%d}" % (cpp_spell(model, p[1], tnames), i))
        elif (not isinstance(p, str) and p[0] == "ref" and not isinstance(p[1], str)
              and p[1][0] == "tp"):
            # `T &` : sa nouvelle valeur revient si `T` est un scalaire (moodit::par_ref).
            out.append(", ::moodit::par_ref(a%d)" % i)
        else:
            out.append(", a%d" % i)
    return "".join(out)


def cpp_grader_stubs(model):
    """Bouchons C++ : déclarations anticipées, classes, puis définitions hors classe."""
    order = cpp_bases_order(model)
    out = []
    # 1. Déclarations anticipées (arguments par défaut des templates ici seulement).
    for usr in order:
        t = model.types[usr]
        if t["outer"]:
            continue
        head = cpp_template_head(t)
        if t["tparams"]:
            parts = []
            for p in t["tparams"]:
                s = ("class " + p[1]) if p[0] == "type" else (p[2] + " " + p[1])
                if len(p) > 3 and p[3] is not None:
                    s += " = " + cpp_spell(model, p[3], cpp_tnames(t))
                parts.append(s)
            head = "template <" + ", ".join(parts) + "> "
        out.append(cpp_ns_wrap(t["ns"], head + ("struct " if t["kind"] == "struct" else "class ") + t["name"] + ";", model.inline_ns))
    # 2. Enums au niveau de leur espace de noms.
    for usr, t in model.types.items():
        if t["kind"] == "enum" and not t["outer"]:
            out.append(cpp_ns_wrap(t["ns"], cpp_enum_def(t), model.inline_ns))
    # 3. Classes.
    defs = []
    for usr in order:
        t = model.types[usr]
        body = cpp_class_body(model, t)
        out.append(cpp_ns_wrap(t["ns"], body, model.inline_ns))
        defs.extend(cpp_class_member_defs(model, t))
    # 3 bis. Noms au fil des énumérations (moodit::nom<E>(), méthodes et fonctions templates).
    out.extend(cpp_enum_names(model))
    # 4. Fonctions libres.
    fdecls, fdefs = [], []
    for f in model.functions:
        for n in f["ar"]:
            d, b = cpp_free_function(model, f, n)
            fdecls.append(cpp_ns_wrap(f["ns"], d, model.inline_ns))
            fdefs.append(cpp_ns_wrap(f["ns"], b, model.inline_ns))
    # Relais de transfert des champs de bouchon, après toutes les déclarations d'un même nom.
    by_ns = {}
    for f in model.functions:
        by_ns.setdefault(tuple(f["ns"]), []).append(f)
    for ns, fs in by_ns.items():
        fdecls.extend(cpp_ns_wrap(list(ns), fw, model.inline_ns) for fw in cpp_champ_forwarders(fs, False))
    return "\n".join(out + fdecls + defs + fdefs) + "\n"


def cpp_virtual_bases(model, t, args=None, depth=0):
    """Bases VIRTUELLES, directes et indirectes, de `t` (références dans les paramètres de `t`)."""
    out = []
    if depth > 32:
        return out
    for b, _access, virtual in t.get("bases_all", []):
        b = cpp_subst(b, args) if args is not None else b
        if virtual:
            out.append(b)
        if b[1] in model.types:
            out.extend(cpp_virtual_bases(model, model.types[b[1]], b[2], depth + 1))
    return out


def cpp_ns_wrap(ns, text, inline=frozenset()):
    """`text` dans ses espaces de noms ; un espace `inline` du code soumis (CppModel.inline_ns)
    le reste — `a::v1::f` comme `a::f` doivent compiler au noteur."""
    if not ns:
        return text
    return "".join("%snamespace %s { " % ("inline " if tuple(ns[:k + 1]) in inline else "", n)
                   for k, n in enumerate(ns)) + "\n" + text + "\n" + "}" * len(ns)


def cpp_enum_names(model):
    """`Nom<::a::E>` de chaque énumération du code soumis, au nom du fil que le serveur emploie
    (cpp_wire_name : model.plain). Sans elles, une méthode template appelée avec un énuméré
    (`c.g(B)`) ne compilait pas au noteur (`moodit_nom` absent). Une énumération imbriquée dans
    un template de classe n'a pas de nom hors instanciation : écartée. PURE."""
    out = []
    for usr, t in model.types.items():
        if t["kind"] != "enum":
            continue
        cur, templated = t, False
        while cur.get("outer"):
            cur = model.types.get(cur["outer"])
            if cur is None or cur["tparams"]:
                templated = True
                break
        if templated:
            continue
        out.append('namespace moodit { template <> struct Nom<%s> { static std::string de() { return "%s"; } }; }'
                   % (model.qual(usr), model.plain(usr)))
    return out


def cpp_enum_def(t):
    vals = ", ".join("%s = %d" % (n, v) for n, v in t["values"])
    under = (" : " + t["underlying"]) if t.get("underlying") else ""
    return "enum %s%s%s { %s };" % ("class " if t["scoped"] else "", t["name"], under, vals)


def cpp_class_head_name(model, t):
    """Nom dans l'en-tête de définition : relatif à l'espace de noms, chaîne des englobants
    comprise pour une imbriquée (définie hors de l'englobant)."""
    parts, cur = [], t
    while cur is not None:
        parts.insert(0, cur["name"])
        cur = model.types.get(cur["outer"]) if cur["outer"] else None
    return "::".join(parts)


def cpp_decl_spell(model, t):
    """Classe dans un DÉCLARATEUR hors classe : sans `::` de tête (après un type de retour,
    `V ::V::f` se lirait `V::V::f`)."""
    s = cpp_self_spell(model, t)
    return s[2:] if s.startswith("::") else s


def cpp_class_body(model, t):
    tn = cpp_tnames(t)
    me = cpp_self_spell(model, t)
    # Hiérarchie TELLE QUELLE (accès, virtualité) : la recherche des noms du harnais dans le
    # noteur est celle du code soumis (losange, domination, `using` sur une base privée).
    bases = ["public virtual ::moodit::Objet"] + [
        "%s %s%s" % (access, "virtual " if virtual else "", cpp_spell(model, b, tn))
        for b, access, virtual in t.get("bases_all", [])]
    # Base d'exception de la bibliothèque (`class Vide : public std::runtime_error`) : le bouchon
    # en dérive aussi, pour qu'un `catch (const std::exception &)` du harnais l'attrape ; son
    # what() est relayé.
    std_init = ""
    if t.get("stdbase"):
        bases.append("public std::" + t["stdbase"])
        std_init = ", std::%s(%s)" % (t["stdbase"], "" if t["stdbase"] == "exception" else '""')
    lines = [cpp_template_head(t) + ("struct " if t["kind"] == "struct" else "class ") + cpp_class_head_name(model, t)
             + " : " + ", ".join(bases) + " {", "public:"]
    # Types imbriqués EN TÊTE (les membres qui suivent les nomment), définis hors de l'englobant.
    for usr2, t2 in model.types.items():
        if t2["outer"] == t["usr"]:
            if t2["kind"] == "enum":
                lines.append("    " + cpp_enum_def(t2))
            else:
                lines.append("    %s %s;" % ("struct" if t2["kind"] == "struct" else "class", t2["name"]))
    # Nom sur le fil.
    if t["tparams"]:
        pieces = []
        for p in t["tparams"]:
            pieces.append("::moodit::nom<%s>()" % p[1] if p[0] == "type" else "::moodit::nom_v<%s>()" % p[1])
        lines.append('    static std::string moodit_nom() { return std::string("%s<") + %s + ">"; }'
                     % (model.plain(t["usr"]), ' + "," + '.join(pieces)))
    else:
        lines.append('    static std::string moodit_nom() { return "%s"; }' % model.plain(t["usr"]))
    # Bases directes, puis bases VIRTUELLES indirectes : c'est la classe la plus dérivée qui
    # initialise une base virtuelle, et le bouchon n'a pas de constructeur par défaut.
    init_bases = [b for b, _a, _v in t.get("bases_all", [])]
    direct = {cpp_spell(model, b, tn) for b in init_bases}
    init_bases += [b for b in cpp_virtual_bases(model, t) if cpp_spell(model, b, tn) not in direct]
    init_bases = list({cpp_spell(model, b, tn): b for b in init_bases}.values())
    base_inits = "".join(", %s(r)" % cpp_spell(model, b, tn) for b in init_bases) + std_init
    base_inits_new = "".join(", %s(::moodit::Rien{})" % cpp_spell(model, b, tn) for b in init_bases) + std_init
    lines.append("    static %s *moodit_cree(long h);" % t["name"])
    lines.append("    %s(::moodit::Rien r, long h) : ::moodit::Objet(h)%s {}" % (t["name"], base_inits))
    lines.append("    explicit %s(::moodit::Rien r)%s {}" % (t["name"], (" : " + base_inits[2:]) if base_inits else ""))
    # `using Base::membre;` du code soumis, au même accès (puis retour à public).
    for u in t.get("member_usings", []):
        lines.append("%s:" % u["access"])
        lines.append("    using %s::%s;" % (cpp_spell(model, u["base"], tn), u["name"]))
    if t.get("member_usings"):
        lines.append("public:")
    if t.get("stdbase"):
        lines.append("    mutable std::string moodit_quoi;")
        lines.append('    const char *what() const noexcept override { moodit_quoi = ::moodit::appel<std::string>("what", moodit_nom(), 0, 0, moodit_h); return moodit_quoi.c_str(); }')
    # Classe abstraite : marqueur virtuel pur ; concrète sous une base abstraite : redéfini.
    if cpp_is_abstract(t):
        lines.append("    virtual void moodit_abstrait() = 0;")
    elif cpp_any_abstract_base(model, t):
        lines.append("    void moodit_abstrait() override {}")
    if t["kind"] != "union":
        if not cpp_is_abstract(t):
            copy_deleted = "copy" in t["deleted"]
            move_deleted = "move" in t["deleted"]
            if copy_deleted:
                lines.append("    %s(const %s &) = delete;" % (t["name"], me))
            else:
                lines.append(('    %s(const %s &o) : ::moodit::Objet(::moodit::nouveau("copy|" + moodit_nom() + '
                              '"|0|1|0|" + std::to_string(o.moodit_h)))%s {}') % (t["name"], me, base_inits_new))
            # Déplacement : déclaré par le code soumis (même `noexcept` : std::vector déplace à la
            # réallocation seulement s'il l'est, sinon il copie — un déplacement faux `noexcept`
            # RÉUSSISSAIT au noteur, qui copiait), ou implicite (ni copie supprimée ni
            # déplacement supprimé ; cpp_stub_move_nothrow). Copie supprimée + déplacement déclaré : type seulement
            # déplaçable, le bouchon le déplace aussi.
            if not move_deleted and (t.get("move_user") or not copy_deleted):
                lines.append(('    %s(%s &&o)%s : ::moodit::Objet(::moodit::nouveau("move|" + moodit_nom() + '
                              '"|0|1|0|" + std::to_string(o.moodit_h)))%s {}')
                             % (t["name"], me, " noexcept" if cpp_stub_move_nothrow(t) else "",
                                base_inits_new))
        lines.append(('    %s &operator=(const %s &o) { ::moodit::appel<void>("assign", moodit_nom(), 0, 1, '
                      'moodit_h, o); return *this; }') % (me, me))
        lines.append(('    %s &operator=(%s &&o) { ::moodit::appel<void>("massign", moodit_nom(), 0, 1, '
                      'moodit_h, o); return *this; }') % (me, me))
    # Constructeurs du code soumis (classe concrète) ; défaut implicite sans constructeur déclaré.
    if not cpp_is_abstract(t):
        ctors = [c for c in t["ctors"] if not c["copy"] and not c["move"]]
        if not t["has_user_ctor"]:
            ctors = [{"params": [], "implicit": True}]
            # Agrégat : un constructeur par champs, dans l'ordre (`V{1, 2}`).
            inst = [f for f in t["fields"] if not f.get("static")]
            if (inst and not t.get("bases_all") and all(not f.get("const") and not f.get("reference") for f in inst)
                    and all(cpp_aggregate_field_ok(f["type"]) for f in inst)):
                ctors.append({"params": [[f["type"], True] for f in inst], "aggregate": True})
        for k, c in enumerate(ctors):
            for n in c.get("ar", cpp_arities(c["params"])):
                if c.get("aggregate") and n == 0:
                    continue
                lines.append(('    %s%s(%s) : ::moodit::Objet(::moodit::nouveau("%s|" + moodit_nom() + "|%d|%d|0"%s))%s {}')
                             % ("explicit " if c.get("explicit") and n == 1 else "", t["name"], cpp_params_decl(model, c["params"], n, tn),
                                "agg" if c.get("aggregate") else "new", k, n,
                                "".join(' + "|" + ::moodit::moodit_code(a%d)' % i for i in range(n)), base_inits_new))
    # Méthodes : relais non virtuels ; le serveur appelle virtuellement. Une méthode TEMPLATE
    # (classe non template seulement, cf. entry_ok) est un relais template : ses arguments de
    # type partent avec l'opération (`call<int>`), le serveur l'instancie pour ceux que le
    # harnais emploie (cpp_instantiations).
    for m in t["methods"]:
        if m["tparams"]:
            mt = [p[1] for p in m["tparams"]]
            for n in m["ar"]:
                ret = cpp_spell(model, m["ret"], mt)
                const = " const" if m["const"] and not m["static"] else ""
                lines.append("    %s%s%s%s %s(%s)%s;" % (cpp_relay_template_head(m["tparams"], model),
                                                       cpp_relay_requires(m["tparams"]),
                                                       "static " if m["static"] else "", ret,
                                                       m["name"],
                                                       cpp_params_decl(model, m["params"], n, mt), const))
            continue
        for n in m["ar"]:
            ret = cpp_spell(model, m["ret"], tn)
            const = " const" if m["const"] else ""
            if m.get("conversion"):
                lines.append("    %soperator %s()%s;" % ("explicit " if m.get("explicit") else "", ret, const))
            elif m["static"]:
                lines.append("    static %s %s(%s);" % (ret, m["name"], cpp_params_decl(model, m["params"], n, tn)))
            else:
                lines.append("    %s %s(%s)%s;" % (ret, m["name"], cpp_params_decl(model, m["params"], n, tn), const))
    # Champs.
    for k, f in enumerate(t["fields"]):
        ft = cpp_spell(model, f["type"], tn)
        if f.get("static"):
            lines.append("    inline static ::moodit::ChampStatique<%s> %s{&%s::moodit_nom, %d};"
                         % (ft, f["name"], me, k))
        elif cpp_has_tp(f["type"]) and not isinstance(f["type"], str) and f["type"][0] == "tp":
            lines.append("    ::moodit::ChampDe<%s> %s = ::moodit::champ<%s>(this, &%s::moodit_nom, %d);"
                         % (ft, f["name"], ft, me, k))
        elif cpp_subobject(model, f["type"]):
            lines.append("    %s &%s = ::moodit::sous_objet<%s>(this, &%s::moodit_nom, %d);"
                         % (ft, f["name"], ft, me, k))
        else:
            lines.append("    ::moodit::Champ<%s> %s{this, &%s::moodit_nom, %d};" % (ft, f["name"], me, k))
    # Relais de transfert des champs de bouchon vers les méthodes templates (cf. deballe).
    lines.extend("    " + fw for fw in cpp_champ_forwarders(
        [m for m in t["methods"] if m["tparams"]], True))
    lines.append("};")
    return "\n".join(lines)


def cpp_any_abstract_base(model, t):
    for b, _a, _v in t.get("bases_all", []):
        bt = model.types[b[1]]
        if cpp_is_abstract(bt) or cpp_any_abstract_base(model, bt):
            return True
    return False


def cpp_class_member_defs(model, t):
    tn = cpp_tnames(t)
    me = cpp_decl_spell(model, t)
    head = cpp_template_head(t)
    out = []
    if cpp_is_abstract(t):
        impl_name = "moodit_impl_" + str(abs(hash(t["usr"])) % 10**9)
        full = cpp_self_spell(model, t)
        out.append(head + "struct %s final : %s { %s(long h) : ::moodit::Objet(h), %s(::moodit::Rien{}) {} void moodit_abstrait() override {} };"
                   % (impl_name, full, impl_name, full))
        impl = "::" + impl_name + ("<" + ", ".join(tn) + ">" if tn else "")
        out.append(head + "%s *%s::moodit_cree(long h) { return new %s(h); }" % (full, me, impl))
    else:
        out.append(head + "%s *%s::moodit_cree(long h) { return new %s(::moodit::Rien{}, h); }" % (me, me, me))
    for m in t["methods"]:
        if m["tparams"]:
            # Méthode template : définition GÉNÉRALE, le nom au fil de ses arguments calculé à
            # l'instanciation (`call<int>`, moodit::nom / nom_v). Le serveur ne sert que les
            # instanciations découvertes (cpp_instantiations) ; une autre n'a pas d'aiguillage
            # (« appel sans aiguillage au serveur », hors STUDENT_ENDED_MARKS) : échec du noteur,
            # que le chemin direct contre-vérifie — une réponse juste part en relecture, jamais à 0, et le noteur compile toujours (pas de spécialisation
            # explicite à faire correspondre à une surcharge).
            mt = [p[1] for p in m["tparams"]]
            for n in m["ar"]:
                ret = cpp_spell(model, m["ret"], mt)
                const = " const" if m["const"] and not m["static"] else ""
                op = 'std::string("%s") + %s' % ("scall" if m["static"] else "call",
                                                  cpp_targs_wire(m["tparams"]))
                out.append(cpp_relay_template_head(m["tparams"]) + cpp_relay_requires(m["tparams"])
                           + '%s %s::%s(%s)%s { return ::moodit::appel<%s>(%s, moodit_nom(), %d, %d, %s%s); }'
                           % (ret, me, m["name"], cpp_params_decl(model, m["params"], n, mt), const, ret, op,
                              m["id"], n, "0" if m["static"] else "moodit_h",
                              cpp_args_list(model, m["params"], n, mt)))
            continue
        for n in m["ar"]:
            ret = cpp_spell(model, m["ret"], tn)
            const = " const" if m["const"] and not m["static"] else ""
            soi = "0" if m["static"] else "moodit_h"
            op = "scall" if m["static"] else "call"
            if m.get("conversion"):
                out.append(head + '%s::operator %s()%s { return ::moodit::appel<%s>("call", moodit_nom(), %d, 0, moodit_h); }'
                           % (me, ret, const, ret, m["id"]))
                continue
            out.append(head + '%s %s::%s(%s)%s { return ::moodit::appel<%s>("%s", moodit_nom(), %d, %d, %s%s); }'
                       % (ret, me, m["name"], cpp_params_decl(model, m["params"], n, tn), const, ret, op, m["id"],
                          n, soi, cpp_args_list(model, m["params"], n, tn)))
    return out


def cpp_server_self(m):
    """Objet par lequel le serveur appelle une méthode : un pointeur CONST pour une méthode const
    — d'une paire const / non const, le vrai C++ prend la const sur un objet const ; sans ce
    pointeur, le serveur appelait la non-const et une version const fausse réussissait. PURE."""
    return "static_cast<const moodit_K *>(moodit_s)" if m.get("const") else "moodit_s"


def cpp_relay_template_head(tparams, model=None):
    """`template <class U, int N> ` d'un relais template (vide sans paramètre). Avec `model` :
    défauts compris (`class T = int`, validés par CppModel.entry_ok), pour la DÉCLARATION — une
    définition hors classe ne les répète pas. PURE."""
    if not tparams:
        return ""
    parts = []
    for k, p in enumerate(tparams):
        part = ("class " + p[1]) if p[0] == "type" else (p[2] + " " + p[1])
        if model is not None and len(p) > 3 and p[3] is not None:
            part += " = " + cpp_spell(model, p[3], [q[1] for q in tparams[:k]])
        elif model is not None and len(p) > 4 and p[4] is True:
            # Défaut NON représentable (`class C = std::less<T>`, `int N = sizeof(T)`) : opaque,
            # le harnais compile ; son nom au fil n'a pas d'aiguillage au serveur (relecture,
            # chemin direct). Valeur : la plus improbable du type (jamais `bool`, 2 valeurs).
            if p[0] == "type":
                part += " = ::moodit::DefautOpaque"
            elif cpp_opaque_value(p) is not None:
                v = cpp_opaque_value(p)
                part += " = " + ("(%s) (%dLL - 1)" % (p[2], v + 1) if v < 0 else "(%s) %dULL" % (p[2], v))
        parts.append(part)
    return "template <" + ", ".join(parts) + "> "


def cpp_opaque_value(p):
    """Valeur du défaut OPAQUE d'un paramètre de template valeur (écrit mais non représentable,
    cpp_relay_template_head) : la plus improbable du type, None pour `bool` ou sans défaut
    opaque. La découverte la lit sur le noteur : une instanciation qui la porte n'est JAMAIS
    servie (cpp_instantiations) — le serveur appellerait le code soumis avec un autre `N` que le
    vrai défaut. PURE."""
    if not (p[0] == "value" and len(p) > 4 and p[4] is True and p[3] is None and p[2] != "bool"):
        return None
    bits, signed = CPP_VALUE_BITS.get(p[2], (64, True))
    return -(1 << (bits - 1)) if signed else (1 << bits) - 1


def cpp_opaque_hit(tparams, refs):
    """Une instanciation porte-t-elle un défaut opaque (cpp_opaque_value) ? PURE."""
    return any(cpp_opaque_value(p) is not None and r == ["v", cpp_opaque_value(p)]
               for p, r in zip(tparams, refs))


def cpp_relay_requires(tparams):
    """` requires (...) ` d'un relais template : aucun paramètre de TYPE déduit à un champ de
    bouchon (moodit::Champ) — le relais de transfert le déballe (cpp_champ_forwarders). Mêmes
    jetons à la déclaration et à la définition. PURE."""
    names = [p[1] for p in tparams if p[0] == "type"]
    if not names:
        return ""
    return "requires (%s) " % " && ".join("!::moodit::est_champ_v<%s>" % n for n in names)


def cpp_champ_forwarders(entries, member):
    """Relais de TRANSFERT, un par nom (et par staticité/constance pour une méthode), des relais
    templates à paramètre de type : choisis seulement si un argument est un champ de bouchon,
    ils le déballent (moodit::deballe) et rappellent le relais. Un opérateur n'en a pas (un
    `operator+` variadique est mal formé). PURE."""
    out, seen = [], set()
    # Méthode à surcharges templates statiques ET non statiques : deux relais `f(MooditA &&...)`
    # ne différeraient que par `static` (« cannot be overloaded », le noteur ne compilait pour
    # aucun harnais) — aucun relais de transfert pour ce nom (un champ part sans aiguillage).
    kinds = collections.defaultdict(set)
    for e in entries:
        kinds[e["name"]].add(bool(member and e.get("static")))
    for e in entries:
        if not any(p[0] == "type" for p in e["tparams"]) or e["name"].startswith("operator") \
                or len(kinds[e["name"]]) > 1:
            continue
        static = member and e.get("static")
        const = member and e.get("const") and not static
        key = (e["name"], bool(static), bool(const))
        if key in seen:
            continue
        seen.add(key)
        callee = ("this->" if member and not static else "") + e["name"]
        out.append("template <class... MooditA> requires (::moodit::champ_parmi<MooditA...>) "
                   "%sdecltype(auto) %s(MooditA &&... a)%s { return %s(::moodit::deballe("
                   "static_cast<MooditA &&>(a))...); }"
                   % ("static " if static else "", e["name"], " const" if const else "", callee))
    return out


def cpp_targs_wire(tparams):
    """Expression C++ du nom au fil des arguments d'un relais template : `<int,4>`, calculée
    à l'instanciation (moodit::nom / nom_v), comme cpp_wire_name côté serveur. PURE."""
    return 'std::string("<") + %s + ">"' % ' + "," + '.join(
        ("::moodit::nom<%s>()" % p[1]) if p[0] == "type" else ("::moodit::nom_v<%s>()" % p[1])
        for p in tparams)


def cpp_free_function(model, f, n):
    tn = [p[1] for p in f["tparams"]]
    head = ""
    ty = '""'
    decl_head = ""
    if f["tparams"]:
        head = cpp_relay_template_head(f["tparams"]) + cpp_relay_requires(f["tparams"])
        decl_head = cpp_relay_template_head(f["tparams"], model) + cpp_relay_requires(f["tparams"])
        ty = cpp_targs_wire(f["tparams"])
    ret = cpp_spell(model, f["ret"], tn)
    rest = "%s %s(%s)" % (ret, f["name"], cpp_params_decl(model, f["params"], n, tn))
    sig = head + rest
    body = sig + ' { return ::moodit::appel<%s>("fcall", %s, %d, %d, 0%s); }' % (ret, ty, f["id"], n, cpp_args_list(model, f["params"], n, tn))
    # Défauts à la DÉCLARATION seulement (une définition ne les répète pas).
    return decl_head + rest + ";", body


# ───────────────────────── Instanciations ─────────────────────────
def cpp_concrete_types(model, insts):
    """Types concrets du serveur : classes non templates + instanciations (références "t")."""
    out = []
    for usr, t in model.types.items():
        if t["kind"] != "enum" and not t["tparams"]:
            out.append(["t", usr, []])
    seen = {cpp_wire_name(model, r) for r in out}
    for r in insts:
        try:
            w = cpp_wire_name(model, r)
        except ValueError:
            continue
        if w not in seen:
            seen.add(w)
            out.append(cpp_full_args(model, r))
    return out


# Bits et signe des types d'un paramètre de template VALEUR (cpp_norm_value).
CPP_VALUE_BITS = {
    "bool": (1, False), "char": (8, True), "signed char": (8, True), "unsigned char": (8, False),
    "short": (16, True), "unsigned short": (16, False), "int": (32, True),
    "unsigned int": (32, False), "long": (64, True), "unsigned long": (64, False),
    "long long": (64, True), "unsigned long long": (64, False)}


def cpp_norm_value(typ, n):
    """Valeur d'un paramètre de template ramenée à l'intervalle de son type : libclang rend un
    `unsigned` en signé replié (`4000000000u` → -294967296), un défaut `unsigned N = -1` vaut
    4294967295 ; `bool` : 0 ou 1. Le nom au fil (`B<4294967295>`) et l'argument écrit au
    serveur sont alors ceux du compilateur. PURE (testée)."""
    if typ == "bool":
        return int(n != 0)
    bits, signed = CPP_VALUE_BITS.get(typ, (64, True))
    n %= 1 << bits
    return n - (1 << bits) if signed and n >= 1 << (bits - 1) else n


def cpp_args_fit(m, args):
    """Une instanciation découverte peut-elle servir CETTE surcharge de méthode template ? La
    découverte ne nomme que `C::f` : chaque argument doit être de la nature de son paramètre
    (valeur pour `int N`, type pour `class T` — sinon le serveur écrivait `f<5>(5 a0)` et ne
    compilait plus), et aucun paramètre ne doit devenir un pointeur vers un scalaire par
    substitution (`T *` avec `T = int`). Refusée, l'instanciation n'a pas d'entrée au serveur : un
    appel la vise quand même → sans aiguillage → échec contre-vérifié par le chemin direct. PURE."""
    for p, a in zip(m["tparams"], args):
        is_value = isinstance(a, list) and len(a) == 2 and a[0] == "v"
        if (p[0] == "value") != is_value:
            return False
    # Une RÉFÉRENCE vers un paramètre de template (`T &`) reste servie : relais inexact déjà
    # contre-vérifié (cpp_inexact_relays). Un POINTEUR, lui, se coderait en tableau au serveur
    # (`moodit::Tab`) quand le noteur envoie l'adresse brute.
    for r in [p[0] for p in m["params"]] + [m["ret"]]:
        after = cpp_scalar_target(cpp_subst(r, args))
        if after is not None and after[0] != "ref" and cpp_scalar_target(r) is None:
            return False
    return True


def cpp_norm_args(tparams, args):
    """Arguments d'une instanciation, valeurs normalisées selon leur paramètre. PURE."""
    out = []
    for k, a in enumerate(args):
        p = tparams[k] if k < len(tparams) else None
        if (p is not None and p[0] == "value" and isinstance(a, list) and len(a) == 2
                and a[0] == "v" and isinstance(a[1], int)):
            a = ["v", cpp_norm_value(p[2], a[1])]
        out.append(a)
    return out


def cpp_full_args(model, r):
    t = model.types[r[1]]
    args = list(r[2])
    for k in range(len(args), len(t["tparams"])):
        # Défaut qui nomme un paramètre précédent (`class U = T`) : substitué par son argument.
        d = t["tparams"][k][3]
        args.append(None if d is None else cpp_subst(d, args))
    return ["t", r[1], args]


def cpp_closure(model, insts, limit=64):
    """Instanciations atteintes depuis celles du harnais : bases et signatures substituées."""
    todo = [cpp_full_args(model, r) for r in insts]
    done, out = set(), []
    while todo and len(out) < limit:
        r = todo.pop()
        w = cpp_wire_name(model, r)
        if w in done:
            continue
        done.add(w)
        out.append(r)
        t = model.types[r[1]]
        refs = [b for b, _a, _v in t.get("bases_all", [])]
        for m in t["methods"]:
            refs.append(m["ret"])
            refs.extend(p[0] for p in m["params"])
        for f in t["fields"]:
            refs.append(f["type"])
        for c in t["ctors"]:
            refs.extend(p[0] for p in c["params"])
        for x in refs:
            for y in cpp_walk_t(cpp_subst(x, r[2])):
                if model.types[y[1]]["tparams"] and not cpp_has_tp(y):
                    todo.append(cpp_full_args(model, y))
    return out


def cpp_walk_t(r):
    if isinstance(r, str):
        return
    if r[0] == "t":
        yield r
        for a in r[2]:
            yield from cpp_walk_t(a)
    elif r[0] in ("cref", "ref", "rref", "ptr"):
        yield from cpp_walk_t(r[1])


def cpp_has_tp(r):
    if isinstance(r, str):
        return False
    if r[0] == "tp":
        return True
    if r[0] == "t":
        return any(cpp_has_tp(a) for a in r[2])
    if r[0] in ("cref", "ref", "rref", "ptr"):
        return cpp_has_tp(r[1])
    return False


def cpp_subtypes(model, concrete, k):
    """Types concrets D tels que D est K ou en dérive, base privée comprise (le plus dérivé
    d'abord) : la conversion du serveur est vérifiée à la compilation (moodit_vers_*)."""
    kw = cpp_wire_name(model, k)

    def bases_of(r):
        t = model.types[r[1]]
        return [cpp_full_args(model, cpp_subst(b, r[2])) for b, _a, _v in t.get("bases_all", [])]

    def derives(r, depth=0):
        if cpp_wire_name(model, r) == kw:
            return depth
        best = None
        for b in bases_of(r):
            d = derives(b, depth + 1)
            if d is not None and (best is None or d < best):
                best = d
        return best
    found = []
    for r in concrete:
        d = derives(r)
        if d is not None:
            found.append((d, r))
    found.sort(key=lambda x: -x[0])
    return [r for _, r in found]


# ───────────────────────── SERVEUR ─────────────────────────
CPP_SERVER_EXTRA = r'''
extern "C" long long moodit_strtoll(const char *, char **, int) __asm__("strtoll");
extern "C" unsigned long long moodit_strtoull(const char *, char **, int) __asm__("strtoull");
extern "C" long double moodit_strtold(const char *, char **) __asm__("strtold");
template <class moodit_Z, class moodit_T> struct moodit_d { using moodit_t = moodit_T; };
// Table des poignées (indice = poignée) et index d'IDENTITÉ haché (adresse, type) -> poignée :
// même objet, même poignée, en temps constant (une recherche linéaire rendait quadratique un
// harnais qui crée des milliers d'objets).
struct moodit_ent { void *moodit_o; const void *moodit_c; const char *moodit_y; void (*moodit_x)(void *); };
static moodit_ent *moodit_tab;
static long moodit_n = 1, moodit_cap;
static long *moodit_index;
static long moodit_index_cap;
static unsigned long moodit_hache(const void *moodit_cle, const char *moodit_ty) {
    unsigned long moodit_x = (unsigned long) moodit_cle * 0x9E3779B97F4A7C15UL
        ^ (unsigned long) moodit_ty * 0xC2B2AE3D27D4EB4FUL;
    return moodit_x ^ (moodit_x >> 29);
}
static void moodit_indexe(long moodit_h) {
    unsigned long moodit_i = moodit_hache(moodit_tab[moodit_h].moodit_c, moodit_tab[moodit_h].moodit_y);
    while (moodit_index[moodit_i & (moodit_index_cap - 1)] > 0) { moodit_i++; }
    moodit_index[moodit_i & (moodit_index_cap - 1)] = moodit_h;
}
static void moodit_reindexe(void) {
    moodit_index_cap = moodit_index_cap ? moodit_index_cap * 2 : 128;
    moodit_index = (long *) moodit_realloc(moodit_index, sizeof(long) * moodit_index_cap);
    for (long moodit_i = 0; moodit_i < moodit_index_cap; moodit_i++) { moodit_index[moodit_i] = 0; }
    for (long moodit_h = 1; moodit_h < moodit_n; moodit_h++) {
        if (moodit_tab[moodit_h].moodit_o) { moodit_indexe(moodit_h); }
    }
}
static long moodit_enregistre(const void *moodit_cle, void *moodit_p, const char *moodit_ty,
                              void (*moodit_del)(void *)) {
    if (moodit_index_cap) {
        unsigned long moodit_i = moodit_hache(moodit_cle, moodit_ty);
        for (;; moodit_i++) {
            long moodit_h = moodit_index[moodit_i & (moodit_index_cap - 1)];
            if (moodit_h == 0) { break; }
            if (moodit_h > 0 && moodit_tab[moodit_h].moodit_o && moodit_tab[moodit_h].moodit_c == moodit_cle
                && moodit_tab[moodit_h].moodit_y == moodit_ty) {
                return moodit_h;
            }
        }
    }
    if (moodit_n >= moodit_cap) {
        moodit_cap = moodit_cap ? moodit_cap * 2 : 64;
        moodit_tab = (moodit_ent *) moodit_realloc(moodit_tab, sizeof(moodit_ent) * moodit_cap);
    }
    moodit_tab[moodit_n] = moodit_ent{moodit_p, moodit_cle, moodit_ty, moodit_del};
    long moodit_h = moodit_n++;
    if (2 * moodit_n >= moodit_index_cap) { moodit_reindexe(); } else { moodit_indexe(moodit_h); }
    return moodit_h;
}
// Objet détruit : retiré de l'index (marque -1, la sonde continue) et de la table.
static void moodit_oublie(long moodit_h) {
    unsigned long moodit_i = moodit_hache(moodit_tab[moodit_h].moodit_c, moodit_tab[moodit_h].moodit_y);
    for (;; moodit_i++) {
        long *moodit_c = &moodit_index[moodit_i & (moodit_index_cap - 1)];
        if (*moodit_c == 0) { break; }
        if (*moodit_c == moodit_h) { *moodit_c = -1; break; }
    }
    moodit_tab[moodit_h].moodit_o = 0;
}
static moodit_ent *moodit_entree(long moodit_h) {
    if (moodit_h <= 0 || moodit_h >= moodit_n || !moodit_tab[moodit_h].moodit_o) { return 0; }
    return &moodit_tab[moodit_h];
}
static long long moodit_lit_ll(const char *moodit_x) { return moodit_strtoll(moodit_x, 0, 10); }
// Un élément de tableau, selon son type (sans <type_traits> : le serveur n'inclut que le code
// soumis) : entier signé par défaut, non signé et flottant par surcharge.
template <class moodit_E> static void moodit_lit_un(const char *moodit_d, char **moodit_c, moodit_E *moodit_v) { *moodit_v = (moodit_E) moodit_strtoll(moodit_d, moodit_c, 10); }
#define moodit_lit_un_def(moodit_T, moodit_F) static void moodit_lit_un(const char *moodit_d, char **moodit_c, moodit_T *moodit_v) { *moodit_v = (moodit_T) moodit_F; }
moodit_lit_un_def(float, moodit_strtold(moodit_d, moodit_c)) moodit_lit_un_def(double, moodit_strtold(moodit_d, moodit_c))
moodit_lit_un_def(long double, moodit_strtold(moodit_d, moodit_c))
moodit_lit_un_def(unsigned char, moodit_strtoull(moodit_d, moodit_c, 10)) moodit_lit_un_def(unsigned short, moodit_strtoull(moodit_d, moodit_c, 10))
moodit_lit_un_def(unsigned int, moodit_strtoull(moodit_d, moodit_c, 10)) moodit_lit_un_def(unsigned long, moodit_strtoull(moodit_d, moodit_c, 10))
moodit_lit_un_def(unsigned long long, moodit_strtoull(moodit_d, moodit_c, 10))
#undef moodit_lit_un_def
// Tableau `V<n>,e0,e1,…` (moodit::Tab du noteur) : copie dans le tas, nullptr pour « N ».
template <class moodit_E> static moodit_E *moodit_lit_tab(const char *moodit_x, long *moodit_nb) {
    *moodit_nb = 0;
    if (!moodit_x || moodit_x[0] != 'V') { return nullptr; }
    char *moodit_c = 0;
    long moodit_l = (long) moodit_strtoll(moodit_x + 1, &moodit_c, 10);
    if (moodit_l < 0 || moodit_l > (1L << 24) || !moodit_c) { return nullptr; }
    moodit_E *moodit_p = new moodit_E[moodit_l > 0 ? moodit_l : 1]();
    for (long moodit_i = 0; moodit_i < moodit_l && *moodit_c == ','; moodit_i++) {
        moodit_lit_un(moodit_c + 1, &moodit_c, &moodit_p[moodit_i]);
    }
    *moodit_nb = moodit_l;
    return moodit_p;
}
static unsigned long long moodit_lit_ull(const char *moodit_x) { return moodit_strtoull(moodit_x, 0, 10); }
static long double moodit_lit_ld(const char *moodit_x) { return moodit_strtold(moodit_x, 0); }
static int moodit_hexv(char moodit_c) { return moodit_c <= '9' ? moodit_c - '0' : moodit_c - 'a' + 10; }
static char *moodit_lit_cstr(const char *moodit_x) {
    if (moodit_x[0] != 'H') { return 0; }
    long moodit_l = 0;
    while (moodit_x[1 + moodit_l]) { moodit_l++; }
    char *moodit_r = (char *) moodit_realloc(0, moodit_l / 2 + 1);
    for (long moodit_i = 0; moodit_i < moodit_l / 2; moodit_i++) {
        moodit_r[moodit_i] = (char) (moodit_hexv(moodit_x[1 + 2 * moodit_i]) * 16 + moodit_hexv(moodit_x[2 + 2 * moodit_i]));
    }
    moodit_r[moodit_l / 2] = 0;
    return moodit_r;
}
// Réponse ENTIÈRE `\n<id>|<tete>H<hexa>\n` d'un seul printf (cf. test_every_reply_is_self_framed) :
// la valeur est lue AVANT (aucun code soumis ne tourne pendant l'écriture), puis mise en
// hexadécimal dans un tampon du serveur qui ne fait que grandir.
static char *moodit_tampon = 0;
static long moodit_capacite = 0;
static void moodit_rep_hex(const char *moodit_id, const char *moodit_tete, const char *moodit_s, long moodit_l) {
    if (2 * moodit_l + 2 > moodit_capacite) {
        moodit_capacite = 2 * moodit_l + 2;
        moodit_tampon = (char *) moodit_realloc(moodit_tampon, moodit_capacite);
        if (!moodit_tampon) { moodit_capacite = 0; moodit_printf("\n%s|err|memoire\n", moodit_id); return; }
    }
    static const char moodit_chiffres[] = "0123456789abcdef";
    moodit_tampon[0] = 'H';
    for (long moodit_i = 0; moodit_i < moodit_l; moodit_i++) {
        moodit_tampon[1 + 2 * moodit_i] = moodit_chiffres[((unsigned char) moodit_s[moodit_i]) >> 4];
        moodit_tampon[2 + 2 * moodit_i] = moodit_chiffres[((unsigned char) moodit_s[moodit_i]) & 15];
    }
    moodit_tampon[1 + 2 * moodit_l] = 0;
    moodit_printf("\n%s|%s%s\n", moodit_id, moodit_tete, moodit_tampon);
}
static void moodit_err(const char *moodit_id, const char *moodit_m) {
    moodit_printf("\n%s|err|%s\n", moodit_id, moodit_m);
}
'''

CPP_SCALAR_READ = {
    "bool": "moodit_lit_ll(moodit_jeton()) != 0",
    "float": "(float) moodit_lit_ld(moodit_jeton())", "double": "(double) moodit_lit_ld(moodit_jeton())",
    "long double": "moodit_lit_ld(moodit_jeton())",
    "unsigned long long": "moodit_lit_ull(moodit_jeton())",
    "unsigned long": "(unsigned long) moodit_lit_ull(moodit_jeton())",
    "unsigned int": "(unsigned int) moodit_lit_ull(moodit_jeton())",
    "unsigned short": "(unsigned short) moodit_lit_ull(moodit_jeton())",
    "unsigned char": "(unsigned char) moodit_lit_ull(moodit_jeton())",
}


class CppServer:
    def __init__(self, model, concrete):
        self.writebacks = []
        self.method_insts = {}
        self.model = model
        self.concrete = concrete
        self.tyvar = {}
        self.decls = []
        for k, r in enumerate(concrete):
            w = cpp_wire_name(model, r)
            self.tyvar[w] = "moodit_ty_%d" % k
            self.decls.append('static const char moodit_ty_%d[] = "%s";' % (k, w))

    def cpp(self, r):
        """Écriture concrète d'un type (aucun paramètre de template)."""
        return cpp_spell(self.model, r, [])

    def known(self, r):
        try:
            return cpp_wire_name(self.model, cpp_full_args(self.model, r)) in self.tyvar
        except (ValueError, KeyError, IndexError):
            return False

    def k_index(self, r):
        return self.tyvar[cpp_wire_name(self.model, cpp_full_args(self.model, r))][len("moodit_ty_"):]

    def read(self, r, var):
        """Lit un argument de type `r` dans `var` ; renvoie (lignes, expression à passer)."""
        m = self.model
        if isinstance(r, str):
            if r == "string":
                # Longueur tirée de l'hexadécimal : `std::string("a\0b", 3)` gardait « a » seul.
                return (["typename moodit_d<moodit_Z, std::string>::moodit_t %s; { const char *moodit_j = moodit_jeton(); char *moodit_c = moodit_lit_cstr(moodit_j); if (moodit_c) { long moodit_n = 0; while (moodit_j[1 + moodit_n]) { moodit_n++; } %s = std::string(moodit_c, (size_t) (moodit_n / 2)); } }" % (var, var)], var)
            if r in CPP_SCALAR_READ:
                return (["typename moodit_d<moodit_Z, %s>::moodit_t %s = %s;" % (r, var, CPP_SCALAR_READ[r])], var)
            return (["typename moodit_d<moodit_Z, %s>::moodit_t %s = (%s) moodit_lit_ll(moodit_jeton());" % (r, var, r)], var)
        tag = r[0]
        if tag == "cstr":
            return (["typename moodit_d<moodit_Z, const char *>::moodit_t %s = moodit_lit_cstr(moodit_jeton());" % var], var)
        target = cpp_scalar_target(r)
        if target and target[0] == "ref":
            # Référence vers un scalaire : variable locale, réécrite au noteur après l'appel.
            lines, ex = self.read(target[1], var)
            self.writebacks.append((target[1], var, None))
            return lines, ex
        if target:
            # Pointeur vers un scalaire : tableau copié (moodit_lit_tab), réécrit s'il n'est pas
            # const.
            elem = "typename moodit_d<moodit_Z, %s>::moodit_t" % target[1]
            lines = ["long %s_n = 0; %s *%s = moodit_lit_tab<%s>(moodit_jeton(), &%s_n);"
                     % (var, elem, var, elem, var)]
            if target[0] == "ptr":
                self.writebacks.append((target[1], var, var + "_n"))
            return lines, var
        if tag in ("cref", "ref", "rref") and isinstance(r[1], str):
            if tag == "cref":
                return self.read(r[1], var)
            if tag == "rref":
                # `int &&`, `std::string &&` : une valeur TEMPORAIRE (prvalue) s'y lie.
                lines, ex = self.read(r[1], var)
                return lines, "static_cast<%s>(%s)" % (self.cpp(r[1]), ex)
            raise ValueError("référence à un scalaire")
        if tag == "t" and m.types[r[1]]["kind"] == "enum":
            return (["typename moodit_d<moodit_Z, %s>::moodit_t %s = (%s) moodit_lit_ll(moodit_jeton());" % (self.cpp(r), var, self.cpp(r))], var)
        if tag in ("cref", "ref", "rref") and r[1][0] == "t" and m.types[r[1][1]]["kind"] == "enum":
            lines, ex = self.read(r[1], var)
            if tag == "rref":
                # `Couleur &&` : la valeur lue est une lvalue, une prvalue seule s'y lie.
                return lines, "static_cast<%s>(%s)" % (self.cpp(r[1]), ex)
            if tag == "ref":
                # `Couleur &` : réécrit au noteur après l'appel (moodit::Ref), comme un scalaire.
                self.writebacks.append(("long long", var, None))
            return lines, ex
        if tag == "t" or (tag in ("cref", "ref", "rref", "ptr") and r[1][0] == "t"):
            obj = r if tag == "t" else r[1]
            if not self.known(obj):
                raise ValueError("type inconnu")
            k = self.k_index(obj)
            lines = ["typename moodit_d<moodit_Z, %s>::moodit_t *%s = moodit_vers_%s(moodit_lit_ll(moodit_jeton()));" % (self.cpp(obj), var, k)]
            if tag == "ptr":
                return (lines, var)
            lines.append("if (!%s) { moodit_err(moodit_id, \"poignee\"); return 1; }" % var)
            if tag == "rref":
                return (lines, "static_cast<%s &&>(*%s)" % (self.cpp(obj), var))
            return (lines, "*" + var)
        raise ValueError(r)

    def reply(self, r, expr):
        """Lignes qui écrivent la réponse pour la valeur `expr` du type `r` (déjà calculée)."""
        m = self.model
        if r == "void":
            return ['moodit_printf("\\n%s|ok|\\n", moodit_id);']
        if isinstance(r, str):
            if r == "string":
                return ['{ const auto &moodit_v = %s; moodit_rep_hex(moodit_id, "ok|", moodit_v.data(), (long) moodit_v.size()); }' % expr]
            if r in ("float", "double", "long double"):
                return ['moodit_printf("\\n%%s|ok|%%La\\n", moodit_id, (long double) (%s));' % expr]
            if r.startswith("unsigned"):
                return ['moodit_printf("\\n%%s|ok|%%llu\\n", moodit_id, (unsigned long long) (%s));' % expr]
            return ['moodit_printf("\\n%%s|ok|%%lld\\n", moodit_id, (long long) (%s));' % expr]
        tag = r[0]
        if tag == "cstr":
            return ['{ const char *moodit_v = %s; if (!moodit_v) { moodit_printf("\\n%%s|ok|N\\n", moodit_id); } else { long moodit_l = 0; while (moodit_v[moodit_l]) { moodit_l++; } moodit_rep_hex(moodit_id, "ok|", moodit_v, moodit_l); } }' % expr]
        if tag in ("cref", "ref") and isinstance(r[1], str):
            return self.reply(r[1], expr)
        if (tag == "t" and m.types[r[1]]["kind"] == "enum") or (
                tag in ("cref", "ref") and r[1][0] == "t" and m.types[r[1][1]]["kind"] == "enum"):
            return ['moodit_printf("\\n%%s|ok|%%lld\\n", moodit_id, (long long) (%s));' % expr]
        if tag == "t":
            if not self.known(r):
                raise ValueError("type inconnu")
            k = self.k_index(r)
            return ['{ %s *moodit_n = new %s(%s); moodit_rend_%s(moodit_id, moodit_n, 1); }' % (self.cpp(r), self.cpp(r), expr, k)]
        if tag in ("cref", "ref", "ptr") and r[1][0] == "t":
            if not self.known(r[1]):
                raise ValueError("type inconnu")
            k = self.k_index(r[1])
            ptr = expr if tag == "ptr" else "&(%s)" % expr
            # `const moodit_K *` : la poignée ne porte pas la constance (le noteur la garde, typée).
            return ['moodit_rend_%s(moodit_id, const_cast<%s *>(%s), 0);' % (k, self.cpp(r[1]), ptr)]
        raise ValueError(r)

    def writeback_lines(self):
        """Lignes `wb|<argument>|<indice>|<valeur>` des arguments par référence ou pointeur vers
        un scalaire, AVANT la réponse : chacune d'un seul printf, valeur lue avant (aucun code
        soumis ne tourne entre elles)."""
        out = []
        for scalar, var, count in self.writebacks:
            k = int(var.rsplit("a", 1)[1])
            if count is None:
                if scalar == "string":
                    out.append('moodit_rep_hex(moodit_id, "wb|%d|0|", %s.data(), (long) %s.size());'
                               % (k, var, var))
                else:
                    out.append(self.wb_printf(scalar, k, "0L", var))
            else:
                out.append("for (long moodit_j = 0; %s && moodit_j < %s; moodit_j++) { %s }"
                           % (var, count, self.wb_printf(scalar, k, "moodit_j", "%s[moodit_j]" % var)))
        return out

    @staticmethod
    def wb_printf(scalar, k, index_expr, value):
        if scalar in ("float", "double", "long double"):
            return 'moodit_printf("\\n%%s|wb|%d|%s|%%La\\n", moodit_id, %s, (long double) (%s));' % (
                k, "%ld", index_expr, value)
        if scalar.startswith("unsigned"):
            return 'moodit_printf("\\n%%s|wb|%d|%s|%%llu\\n", moodit_id, %s, (unsigned long long) (%s));' % (
                k, "%ld", index_expr, value)
        return 'moodit_printf("\\n%%s|wb|%d|%s|%%lld\\n", moodit_id, %s, (long long) (%s));' % (
            k, "%ld", index_expr, value)

    def call_block(self, params, n, call_expr_fmt, ret, self_lines=()):
        """Bloc : lit n arguments, vérifie l'appel par `requires`, appelle, répond."""
        lines = list(self_lines)
        names = []
        self.writebacks = []
        for i in range(n):
            ls, ex = self.read(params[i][0], "moodit_a%d" % i)
            lines.extend(ls)
            names.append(ex)
        call = call_expr_fmt % ", ".join(names)
        wb = ["    " + l for l in self.writeback_lines()]
        self.writebacks = []
        lines.append("if constexpr (requires { %s; }) {" % call)
        target = cpp_scalar_target(ret) if not isinstance(ret, str) else None
        if not isinstance(ret, str) and ret[0] == "t" and self.model.types[ret[1]]["kind"] != "enum":
            # Objet rendu PAR VALEUR : construit directement dans le tas (élision), possédé par
            # le bouchon du noteur.
            if not self.known(ret):
                raise ValueError("type inconnu")
            lines.append("    auto *moodit_n = new %s(%s);" % (self.cpp(ret), call))
            lines.extend(wb)
            lines.append("    moodit_rend_%s(moodit_id, moodit_n, 1);" % self.k_index(ret))
        elif ret == "void":
            lines.append("    %s;" % call)
            lines.extend(wb)
            lines.extend("    " + l for l in self.reply("void", ""))
        elif target or (not isinstance(ret, str) and ret[0] == "cptr"):
            # Référence ou pointeur vers un scalaire RENDU : sa valeur (copie au noteur).
            scalar = ret[1]
            lines.append("    decltype(auto) moodit_r = %s;" % call)
            lines.extend(wb)
            if ret[0] == "ref":
                lines.extend("    " + l for l in self.reply(scalar, "moodit_r"))
            else:
                lines.append('    if (!moodit_r) { moodit_printf("\\n%s|ok|N\\n", moodit_id); } else {')
                lines.extend("        " + l for l in self.reply(scalar, "*moodit_r"))
                lines.append("    }")
        else:
            lines.append("    decltype(auto) moodit_r = %s;" % call)
            lines.extend(wb)
            lines.extend("    " + l for l in self.reply(ret, "moodit_r"))
        lines.append("} else { moodit_err(moodit_id, \"appel\"); }")
        lines.append("return 1;")
        return lines

    def type_block(self, r):
        """Conversion, enregistrement, destruction et aiguillage d'un type concret."""
        m = self.model
        k = self.k_index(r)
        K = self.cpp(r)
        subs = cpp_subtypes(m, self.concrete, r)
        out = []
        # Template : le `requires` est alors un vrai repli — non template, un destructeur
        # protégé (`protected: ~Forme()`) était une erreur dure et le serveur ne compilait pas.
        out.append("template <class moodit_Z = int> static void moodit_del_%s(void *moodit_p) { using moodit_T = typename moodit_d<moodit_Z, %s>::moodit_t; if constexpr (requires (moodit_T *moodit_q) { delete moodit_q; }) { delete (moodit_T *) moodit_p; } }" % (k, K))
        # Conversion vers la base par un cast C, vérifié à la compilation : il franchit une base
        # privée (le harnais l'atteint par un `using` public) ; une base AMBIGUË (losange non
        # virtuel) n'a pas de conversion — l'appel est refusé, il ne casse pas le serveur.
        conv = ["template <class moodit_Z = int> static %s *moodit_vers_%s(long moodit_h) {" % (K, k),
                "    moodit_ent *moodit_e = moodit_entree(moodit_h);",
                "    if (!moodit_e) { return 0; }"]
        for d in subs:
            conv.append("    if (moodit_e->moodit_y == moodit_ty_%s) { if constexpr (requires (typename moodit_d<moodit_Z, %s>::moodit_t *moodit_x) { (%s *) moodit_x; }) { return (%s *) (%s *) moodit_e->moodit_o; } else { return 0; } }"
                        % (self.k_index(d), self.cpp(d), K, K, self.cpp(d)))
        conv.append("    return 0;")
        conv.append("}")
        out.extend(conv)
        out.append("static void moodit_rend_%s(const char *moodit_id, %s *moodit_p, int moodit_neuf);" % (k, K))
        return out

    def rend_def(self, r):
        m = self.model
        t = m.types[r[1]]
        k = self.k_index(r)
        K = self.cpp(r)
        subs = cpp_subtypes(m, self.concrete, r)
        lines = ["static void moodit_rend_%s(const char *moodit_id, %s *moodit_p, int moodit_neuf) {" % (k, K),
                 "    if (!moodit_p) { moodit_printf(\"\\n%s|ok|N\\n\", moodit_id); return; }"]
        if t["polymorphic"]:
            for d in subs:
                if cpp_wire_name(m, d) == cpp_wire_name(m, r):
                    continue
                kd = self.k_index(d)
                lines.append("    if (auto *moodit_q = dynamic_cast<%s *>(moodit_p)) { long moodit_h = moodit_enregistre(dynamic_cast<const void *>(moodit_p), moodit_q, moodit_ty_%s, moodit_del_%s<>); moodit_printf(\"\\n%%s|ok|%%ld:%s\\n\", moodit_id, moodit_h); return; }"
                             % (self.cpp(d), kd, kd, cpp_wire_name(m, d)))
            key = "dynamic_cast<const void *>(moodit_p)"
        else:
            key = "(const void *) moodit_p"
        lines.append("    long moodit_h = moodit_enregistre(%s, moodit_p, moodit_ty_%s, moodit_del_%s<>);" % (key, k, k))
        lines.append("    moodit_printf(\"\\n%%s|ok|%%ld:%s\\n\", moodit_id, moodit_h);" % cpp_wire_name(m, r))
        lines.append("    (void) moodit_neuf;")
        lines.append("}")
        return lines

    def dispatch(self, r):
        m = self.model
        t = m.types[r[1]]
        k = self.k_index(r)
        K = self.cpp(r)
        targs = r[2]
        L = ["template <class moodit_Z> static int moodit_t_%s(const char *moodit_id, const char *moodit_op, long moodit_m, long moodit_ar, long moodit_soi) {" % k,
             "    using moodit_K = typename moodit_d<moodit_Z, %s>::moodit_t;" % K]

        def sub(x):
            return cpp_subst(x, targs)
        # Constructeurs.
        ctors = [c for c in t["ctors"] if not c["copy"] and not c["move"]]
        if not t["has_user_ctor"]:
            ctors = [{"params": []}]
            inst = [f for f in t["fields"] if not f.get("static")]
            if (inst and not t.get("bases_all") and all(not f.get("const") and not f.get("reference") for f in inst)
                    and all(cpp_aggregate_field_ok(f["type"]) for f in inst)):
                ctors.append({"params": [[f["type"], True] for f in inst], "aggregate": True})
        for ci_, c in enumerate(ctors):
            for n in c.get("ar", cpp_arities(c["params"])):
                op = "agg" if c.get("aggregate") else "new"
                try:
                    ps = [[sub(p[0]), p[1]] for p in c["params"]]
                    blk = self.ctor_block(ps, n, k, c.get("aggregate"))
                except ValueError:
                    continue
                L.append('    if (moodit_egal(moodit_op, "%s") && moodit_m == %d && moodit_ar == %d) {' % (op, ci_, n))
                L.extend("        " + x for x in blk)
                L.append("    }")
        # Copie, déplacement, affectations.
        L.append('    if (moodit_egal(moodit_op, "copy") || moodit_egal(moodit_op, "move")) {')
        L.append("        moodit_K *moodit_s = moodit_vers_%s(moodit_lit_ll(moodit_jeton()));" % k)
        L.append('        if (!moodit_s) { moodit_err(moodit_id, "poignee"); return 1; }')
        L.append('        if (moodit_egal(moodit_op, "copy")) {')
        L.append("            if constexpr (requires { new moodit_K(*moodit_s); }) { moodit_K *moodit_n = new moodit_K(*moodit_s); moodit_rend_%s(moodit_id, moodit_n, 1); } else { moodit_err(moodit_id, \"copie\"); }" % k)
        L.append("        } else {")
        L.append("            if constexpr (requires { new moodit_K(static_cast<moodit_K &&>(*moodit_s)); }) { moodit_K *moodit_n = new moodit_K(static_cast<moodit_K &&>(*moodit_s)); moodit_rend_%s(moodit_id, moodit_n, 1); } else { moodit_err(moodit_id, \"deplacement\"); }" % k)
        L.append("        }")
        L.append("        return 1;")
        L.append("    }")
        L.append('    if (moodit_egal(moodit_op, "assign") || moodit_egal(moodit_op, "massign")) {')
        L.append("        moodit_K *moodit_d2 = moodit_vers_%s(moodit_soi);" % k)
        L.append("        moodit_K *moodit_s = moodit_vers_%s(moodit_lit_ll(moodit_jeton()));" % k)
        L.append('        if (!moodit_d2 || !moodit_s) { moodit_err(moodit_id, "poignee"); return 1; }')
        L.append('        if (moodit_egal(moodit_op, "assign")) {')
        L.append('            if constexpr (requires { *moodit_d2 = *moodit_s; }) { *moodit_d2 = *moodit_s; moodit_printf("\\n%s|ok|\\n", moodit_id); } else { moodit_err(moodit_id, "affectation"); }')
        L.append("        } else {")
        L.append('            if constexpr (requires { *moodit_d2 = static_cast<moodit_K &&>(*moodit_s); }) { *moodit_d2 = static_cast<moodit_K &&>(*moodit_s); moodit_printf("\\n%s|ok|\\n", moodit_id); } else { moodit_err(moodit_id, "affectation"); }')
        L.append("        }")
        L.append("        return 1;")
        L.append("    }")
        # Méthodes (une méthode template : une entrée par instanciation qu'emploie le harnais,
        # `call<int>` ; classe non template seulement).
        for mm in t["methods"]:
            if mm["tparams"]:
                for margs in self.method_insts.get((r[1], mm["id"]), []):
                    spelled = "<" + ", ".join(self.cpp(a) for a in margs) + ">"
                    wire = "<" + ",".join(cpp_wire_name(m, a) for a in margs) + ">"
                    for n in mm["ar"]:
                        try:
                            ps = [[cpp_subst(p[0], margs), p[1]] for p in mm["params"]]
                            ret = cpp_subst(mm["ret"], margs)
                            if mm["static"]:
                                blk = self.call_block(ps, n, "moodit_K::template " + mm["name"]
                                                      + spelled + "(%s)", ret)
                                op = "scall"
                            else:
                                self_lines = ["moodit_K *moodit_s = moodit_vers_%s(moodit_soi);" % k,
                                              'if (!moodit_s) { moodit_err(moodit_id, "poignee"); return 1; }']
                                blk = self.call_block(ps, n, cpp_server_self(mm) + "->template "
                                                      + mm["name"] + spelled + "(%s)", ret,
                                                      self_lines)
                                op = "call"
                        except ValueError:
                            continue
                        L.append('    if (moodit_egal(moodit_op, "%s%s") && moodit_m == %d && moodit_ar == %d) {'
                                 % (op, wire, mm["id"], n))
                        L.extend("        " + x for x in blk)
                        L.append("    }")
                continue
            for n in mm["ar"]:
                try:
                    ps = [[sub(p[0]), p[1]] for p in mm["params"]]
                    ret = sub(mm["ret"])
                    if mm["static"]:
                        blk = self.call_block(ps, n, "moodit_K::" + mm["name"] + "(%s)", ret)
                        op = "scall"
                    else:
                        self_lines = ["moodit_K *moodit_s = moodit_vers_%s(moodit_soi);" % k,
                                      'if (!moodit_s) { moodit_err(moodit_id, "poignee"); return 1; }']
                        name = ("operator " + self.cpp(ret)) if mm.get("conversion") else mm["name"]
                        fmt = (cpp_server_self(mm) + "->" + name + "(%s)")
                        blk = self.call_block(ps, n, fmt, ret, self_lines)
                        op = "call"
                except ValueError:
                    continue
                L.append('    if (moodit_egal(moodit_op, "%s") && moodit_m == %d && moodit_ar == %d) {' % (op, mm["id"], n))
                L.extend("        " + x for x in blk)
                L.append("    }")
        # Champs.
        for fi, f in enumerate(t["fields"]):
            ft = sub(f["type"])
            # Bloc retiré en entier si un type du champ n'est pas relayable : la réponse levait
            # ValueError APRÈS l'ouverture du bloc, et l'accolade manquante cassait le serveur
            # (champ `int *p` d'une classe sans méthode).
            mark = len(L)
            try:
                if f.get("static"):
                    get = self.reply(ft, "moodit_K::" + f["name"])
                    rd, ex = self.read(ft, "moodit_v")
                    L.append('    if (moodit_egal(moodit_op, "sget") && moodit_m == %d) {' % fi)
                    L.extend("        " + x for x in get)
                    L.append("        return 1;")
                    L.append("    }")
                    if not f.get("const"):
                        L.append('    if (moodit_egal(moodit_op, "sset") && moodit_m == %d) {' % fi)
                        L.extend("        " + x for x in rd)
                        L.append("        moodit_K::%s = %s;" % (f["name"], ex))
                        L.append('        moodit_printf("\\n%s|ok|\\n", moodit_id);')
                        L.append("        return 1;")
                        L.append("    }")
                    continue
                L.append('    if ((moodit_egal(moodit_op, "get") || moodit_egal(moodit_op, "set") || moodit_egal(moodit_op, "sub")) && moodit_m == %d) {' % fi)
                L.append("        moodit_K *moodit_s = moodit_vers_%s(moodit_soi);" % k)
                L.append('        if (!moodit_s) { moodit_err(moodit_id, "poignee"); return 1; }')
                if cpp_subobject(self.model, ft):
                    if not self.known(ft):
                        raise ValueError("type inconnu")
                    # Champ objet `const P` (ou `const P &`) : la poignée rendue ne s'écrit que
                    # par les membres const du bouchon ; sans le const_cast, le serveur ne
                    # compilait pas (`const P *` vers `P *`), et tout cas partait en relecture.
                    L.append("        moodit_rend_%s(moodit_id, const_cast<%s *>(&moodit_s->%s), 0);"
                             % (self.k_index(ft), self.cpp(ft), f["name"]))
                    L.append("        return 1;")
                    L.append("    }")
                    continue
                get = self.reply(ft, "moodit_s->" + f["name"])
                L.append('        if (moodit_egal(moodit_op, "get")) {')
                L.extend("            " + x for x in get)
                L.append("            return 1;")
                L.append("        }")
                if not f.get("const"):
                    rd, ex = self.read(ft, "moodit_v")
                    L.extend("        " + x for x in rd)
                    L.append("        moodit_s->%s = %s;" % (f["name"], ex))
                    L.append('        moodit_printf("\\n%s|ok|\\n", moodit_id);')
                L.append("        return 1;")
                L.append("    }")
            except ValueError:
                del L[mark:]
                continue
        # what() d'une exception soumise (bouchon dérivé d'une exception de la bibliothèque).
        L.append('    if (moodit_egal(moodit_op, "what")) {')
        L.append("        moodit_K *moodit_s = moodit_vers_%s(moodit_soi);" % k)
        L.append('        if (!moodit_s) { moodit_err(moodit_id, "poignee"); return 1; }')
        L.append("        if constexpr (requires { moodit_s->what(); }) {")
        L.extend("            " + x for x in self.reply(["cstr"], "moodit_s->what()"))
        L.append('        } else { moodit_err(moodit_id, "what"); }')
        L.append("        return 1;")
        L.append("    }")
        L.append("    (void) moodit_m; (void) moodit_ar; (void) moodit_soi;")
        L.append("    return 0;")
        L.append("}")
        return L

    def exception_helper(self, r):
        """Copie, dans le tas, d'une exception d'un type soumis attrapée par le serveur : le
        noteur la relance (bouchon possédé), du même type."""
        k = self.k_index(r)
        return ["template <class moodit_Z> static void moodit_exc_%s(const char *moodit_id, const typename moodit_d<moodit_Z, %s>::moodit_t &moodit_e) {" % (k, self.cpp(r)),
                "    using moodit_K = typename moodit_d<moodit_Z, %s>::moodit_t;" % self.cpp(r),
                "    if constexpr (requires { new moodit_K(moodit_e); }) {",
                "        moodit_K *moodit_n = new moodit_K(moodit_e);",
                "        long moodit_h = moodit_enregistre((const void *) moodit_n, moodit_n, moodit_ty_%s, moodit_del_%s<>);" % (k, k),
                '        moodit_printf("\\n%%s|exc|o|%%ld:%s\\n", moodit_id, moodit_h);' % cpp_wire_name(self.model, r),
                '    } else { moodit_printf("\\n%s|exc|x|\\n", moodit_id); }',
                "}"]

    def ctor_block(self, params, n, k, aggregate):
        lines = []
        names = []
        for i in range(n):
            ls, ex = self.read(params[i][0], "moodit_a%d" % i)
            lines.extend(ls)
            names.append(ex)
        args = ", ".join(names)
        new = ("new moodit_K{%s}" if aggregate else "new moodit_K(%s)") % args
        lines.append("if constexpr (requires { %s; }) { moodit_K *moodit_n = %s; moodit_rend_%s(moodit_id, moodit_n, 1); } else { moodit_err(moodit_id, \"constructeur\"); }" % (new, new, k))
        lines.append("return 1;")
        return lines

    def functions(self, finsts):
        """Fonctions libres (et instanciations de templates de fonction)."""
        m = self.model
        L = ["template <class moodit_Z> static int moodit_fonctions(const char *moodit_id, const char *moodit_ty, long moodit_m, long moodit_ar) {"]
        for f in m.functions:
            targ_sets = [None] if not f["tparams"] else [a for (fid, a) in finsts if fid == f["id"]]
            for targs in targ_sets:
                name = "::" + "::".join(f["ns"] + [f["name"]])
                if targs is not None:
                    tyname = "<" + ",".join(cpp_wire_name(m, a) for a in targs) + ">"
                    name += "<" + ", ".join(cpp_spell(m, a, []) for a in targs) + ">"
                else:
                    tyname = ""
                for n in f["ar"]:
                    try:
                        ps = [[cpp_subst(p[0], targs), p[1]] for p in f["params"]]
                        blk = self.call_block(ps, n, name + "(%s)", cpp_subst(f["ret"], targs))
                    except ValueError:
                        continue
                    L.append('    if (moodit_egal(moodit_ty, "%s") && moodit_m == %d && moodit_ar == %d) {' % (tyname, f["id"], n))
                    L.extend("        " + x for x in blk)
                    L.append("    }")
        L.append("    (void) moodit_id; (void) moodit_ty; (void) moodit_m; (void) moodit_ar;")
        L.append("    return 0;")
        L.append("}")
        return L


def cpp_server_source(model, student_source, insts=(), finsts=()):
    """Programme ÉTUDIANT C++ : son code (main renommé) + aiguillage typé, après lui, SANS
    en-tête (cf. C_SERVER_RUNTIME). PURE (testée). Chaque appel est vérifié par `requires` dans
    un template : un membre que l'inventaire voit mais qui n'est pas appelable tel quel (surcharge
    ambiguë, membre supprimé) répond une erreur au lieu de faire échouer la compilation."""
    concrete = cpp_concrete_types(model, cpp_closure(model, insts))
    srv = CppServer(model, concrete)
    # Instanciations des méthodes templates : ((type, méthode), arguments) dans finsts.
    for key, margs in finsts:
        if isinstance(key, tuple):
            srv.method_insts.setdefault(key, []).append(margs)
    parts = ["#define main __moodit_student_main", student_source or "", "#undef main"]
    parts += ["#undef %s" % word for word in CPP_SERVER_KEYWORDS]
    parts += [C_SERVER_RUNTIME, CPP_SERVER_EXTRA]
    parts.extend(srv.decls)
    blocks, rends, disp, excs = [], [], [], []
    for r in concrete:
        blocks.extend(srv.type_block(r))
    for r in concrete:
        rends.extend(srv.rend_def(r))
    dispatched = []
    for r in concrete:
        try:
            disp.extend(srv.dispatch(r))
            dispatched.append(r)
        except ValueError:
            pass
    # Exceptions des types soumis : les plus dérivées d'abord (la première clause qui convient).
    def depth(r):
        t, d = model.types[r[1]], 0
        for b, _a, _v in t.get("bases_all", []):
            d = max(d, 1 + depth(cpp_full_args(model, cpp_subst(b, r[2]))))
        return d
    catchable = sorted((r for r in concrete if not model.types[r[1]]["abstract"]),
                       key=lambda r: -depth(r))
    for r in catchable:
        excs.extend(srv.exception_helper(r))
    parts += blocks + rends + disp + excs + srv.functions(finsts)
    parts.append("static void moodit_traite_brut(const char *moodit_id, const char *moodit_op, const char *moodit_ty) {")
    parts.append('    if (moodit_egal(moodit_op, "del")) {')
    parts.append("        moodit_ent *moodit_e = moodit_entree(moodit_lit_ll(moodit_ty));")
    parts.append('        if (moodit_e) { void *moodit_p = moodit_e->moodit_o; moodit_oublie(moodit_lit_ll(moodit_ty)); moodit_e->moodit_x(moodit_p); }')
    parts.append('        moodit_printf("\\n%s|ok|\\n", moodit_id);')
    parts.append("        return;")
    parts.append("    }")
    parts.append("    long moodit_m = moodit_lit_ll(moodit_jeton());")
    parts.append("    long moodit_ar = moodit_lit_ll(moodit_jeton());")
    parts.append("    long moodit_soi = moodit_lit_ll(moodit_jeton());")
    parts.append('    if (moodit_egal(moodit_op, "fcall")) { if (moodit_fonctions<int>(moodit_id, moodit_ty, moodit_m, moodit_ar)) { return; } }')
    for r in dispatched:
        k = srv.k_index(r)
        parts.append('    else if (moodit_egal(moodit_ty, moodit_ty_%s)) { if (moodit_t_%s<int>(moodit_id, moodit_op, moodit_m, moodit_ar, moodit_soi)) { return; } }' % (k, k))
    parts.append('    moodit_err(moodit_id, "inconnu");')
    parts.append("}")
    # Une exception du code soumis ne termine plus le serveur : relayée au noteur, du même type.
    parts.append("static void moodit_traite(const char *moodit_id, const char *moodit_op, const char *moodit_ty) {")
    parts.append("    try {")
    parts.append("        moodit_traite_brut(moodit_id, moodit_op, moodit_ty);")
    for r in catchable:
        parts.append("    } catch (const %s &moodit_e) {" % srv.cpp(r))
        parts.append("        moodit_exc_%s<int>(moodit_id, moodit_e);" % srv.k_index(r))
    for name in CPP_STD_EXCEPTIONS:
        if name in model.std_exceptions:
            parts.append("    } catch (const std::%s &moodit_e) {" % name)
            # what() lu AVANT d'écrire : une redéfinition soumise qui imprime ne coupe pas la ligne.
            parts.append("        const char *moodit_q = moodit_e.what(); long moodit_l = 0;")
            parts.append("        while (moodit_q && moodit_q[moodit_l]) { moodit_l++; }")
            parts.append('        moodit_rep_hex(moodit_id, "exc|s|%s|", moodit_q ? moodit_q : "", moodit_l);' % name)
    parts.append("    } catch (int moodit_e) {")
    parts.append('        moodit_printf("\\n%s|exc|i|%d\\n", moodit_id, moodit_e);')
    parts.append("    } catch (const char *moodit_e) {")
    parts.append('        long moodit_l = 0; while (moodit_e && moodit_e[moodit_l]) { moodit_l++; }')
    parts.append('        moodit_rep_hex(moodit_id, "exc|c|", moodit_e ? moodit_e : "", moodit_l);')
    parts.append("    } catch (...) {")
    parts.append('        moodit_printf("\\n%s|exc|x|\\n", moodit_id);')
    parts.append("    }")
    parts.append("}")
    parts.append(r"""
int main(void) {
    while (moodit_lit_ligne()) {
        char *moodit_fin = moodit_cherche(moodit_ligne, '\n');
        if (moodit_fin) { *moodit_fin = 0; }
        if (!moodit_ligne[0]) { continue; }
        moodit_reste = moodit_ligne;
        const char *moodit_i = moodit_jeton();
        const char *moodit_o = moodit_jeton();
        const char *moodit_n = moodit_jeton();
        moodit_traite(moodit_i, moodit_o, moodit_n);
        moodit_fflush(moodit_stdout);
    }
    return 0;
}
""")
    return "\n".join(parts)


def cpp_harness_usings(model, harness_code):
    """Lignes d'en-tête du corps du harnais : les `using` de `std` du code soumis, puis
    `using ::nom;` pour chaque nom soumis de premier niveau qu'il emploie (déclaration de bloc :
    trouvée avant la directive, le nom de l'étudiant gagne). FONCTION PURE (testée)."""
    if not model.std_usings:
        return ""
    lines = [("using namespace std;" if kind == "namespace" else "using ::%s;" % "::".join(q))
             for kind, q in model.std_usings]
    names = sorted({f["name"] for f in model.functions if not f.get("ns")}
                   | {t["name"] for t in model.types.values() if not t.get("ns") and t.get("outer") is None})
    lines += ["using ::%s;" % n for n in names if harness_mentions(harness_code, n)]
    return "".join(l + "\n" for l in lines)


def cpp_grader_source(model, harness_code, nonce, insts=()):
    """Programme NOTEUR C++ : runtime, bouchons de tout le code soumis (modèle VALIDÉ, aucune
    ligne du code soumis), harnais booléen et nonce. PURE (testée). `insts` : instanciations de
    templates qu'emploie le harnais (cpp_instantiations), pour les fabriques du noteur."""
    concrete = cpp_concrete_types(model, cpp_closure(model, insts))
    fab = ["namespace moodit {", "Objet *fabrique(const std::string &dyn, long h) {"]
    throws = ["[[noreturn]] void lance(const std::string &dyn, long h) {"]
    for r in concrete:
        t = model.types[r[1]]
        if t["abstract"]:
            continue
        spelled = cpp_spell(model, r, [])
        fab.append('    if (dyn == "%s") { return new %s(Rien{}, h); }' % (cpp_wire_name(model, r), spelled))
        throws.append('    if (dyn == "%s") { throw %s(Rien{}, h); }' % (cpp_wire_name(model, r), spelled))
    fab += ["    return nullptr;", "}"]
    throws += ["    throw Inconnue{};", "}", "}"]
    usings = "".join(("using namespace ::%s;\n" if kind == "namespace" else "using ::%s;\n")
                     % "::".join(q) for kind, q in model.usings)
    return (c_grader_header(True) + C_RUNTIME + CPP_GRADER_GUARD + CPP_GRADER_RUNTIME + r"""
void moodit::identifiant(char *sortie) {
    unsigned char brut[8];
    FILE *alea = fopen("/dev/urandom", "rb");
    if (!alea || fread(brut, 1, sizeof brut, alea) != sizeof brut) {
        fprintf(stderr, "[MOODIT] alea indisponible\n");
        exit(4);
    }
    fclose(alea);
    for (int i = 0; i < 8; i++) { sprintf(sortie + i * 2, "%02x", brut[i]); }
    sortie[16] = '\0';
}
""" + cpp_grader_stubs(model) + "\n".join(fab + throws) + "\n" + usings + r"""
static int moodit_harnais(void) {
""" + cpp_harness_usings(model, harness_code) + harness_verbatim(harness_code) + r"""
}

int main(void) {
    const int moodit_ok = moodit_protege(moodit_harnais);
    ::moodit::fini() = true;
    if (moodit_ok) {
        fputc(10, stderr);
        fputs(""" + '"' + nonce + '"' + r""", stderr);
        fputc(10, stderr);
        fflush(stderr);
        return 0;
    }
    return 1;
}
""")


def cpp_parse_spelling(model, spelling):
    """Type C++ écrit (canonique, par clang) -> référence du modèle, ou None."""
    names = {}
    for t in model.types.values():
        names[model.plain(t["usr"])] = t["usr"]
    # clang écrit un type d'un espace `inline` SANS cet espace (`a::B<int>` pour `a::v1::B`) :
    # nom court aussi, s'il n'est pas ambigu — sinon aucune instanciation n'était servie.
    if getattr(model, "inline_ns", None):
        short = {}
        for full, usr in names.items():
            parts = full.split("::")
            kept = [p for k, p in enumerate(parts[:-1])
                    if tuple(parts[:k + 1]) not in model.inline_ns] + parts[-1:]
            alias = "::".join(kept)
            if alias != full and alias not in names:
                short[alias] = usr if short.get(alias, usr) == usr else None
        names.update({a: u for a, u in short.items() if u is not None})
    toks, i = [], 0
    sp = spelling.replace("std::basic_string<char>", "string").replace("std::string", "string")
    while i < len(sp):
        ch = sp[i]
        if ch.isspace():
            i += 1
        elif ch == "'":
            # Littéral caractère (`K<'a'>`, `K<'\xfd'>`) : sa valeur d'octet, normalisée ensuite
            # selon le type du paramètre (cpp_norm_args).
            m = re.match(r"'(?:([^\\'])|\\x([0-9a-fA-F]{1,2})|\\([0-7]{1,3})|\\([nrt0\\'\"]))'",
                         sp[i:])
            if not m:
                return None
            if m.group(1):
                value = ord(m.group(1))
            elif m.group(2):
                value = int(m.group(2), 16)
            elif m.group(3):
                value = int(m.group(3), 8)
            else:
                value = {"n": 10, "r": 13, "t": 9, "0": 0, "\\": 92, "'": 39, '"': 34}[m.group(4)]
            if value > 255:
                return None
            toks.append(str(value)); i += m.end()
        elif ch in "<>,*":
            toks.append(ch); i += 1
        elif ch.isalnum() or ch in "_:-":
            j = i
            while j < len(sp) and (sp[j].isalnum() or sp[j] in "_:-"):
                j += 1
            toks.append(sp[i:j]); i = j
        else:
            return None
    # Mots composés (unsigned int, long long…).
    merged = []
    for tk in toks:
        if merged and merged[-1] in ("unsigned", "long", "signed", "unsigned long", "long long") \
                and tk in ("int", "long", "short", "char", "long long", "double"):
            merged[-1] = merged[-1] + " " + tk
        elif merged and merged[-1] == "unsigned long" and tk == "long":
            merged[-1] = "unsigned long long"
        else:
            merged.append(tk)
    toks = [{"unsigned": "unsigned int", "long int": "long", "unsigned long int": "unsigned long",
             "long long int": "long long", "short int": "short"}.get(t, t) for t in merged]
    pos = [0]

    def one():
        name = toks[pos[0]]; pos[0] += 1
        if name.lstrip("-").isdigit():
            return ["v", int(name)]
        if name in ("true", "false"):
            return ["v", int(name == "true")]
        if name in CPP_SCALARS or name == "string":
            r = name
        elif name in names:
            args = []
            if pos[0] < len(toks) and toks[pos[0]] == "<":
                pos[0] += 1
                # `B<>` : clang n'écrit pas les arguments égaux à leur défaut (`B<int>` y est
                # relu `B<>`) — les défauts sont repris par cpp_full_args.
                if toks[pos[0]] == ">":
                    pos[0] += 1
                else:
                    while True:
                        args.append(one())
                        if toks[pos[0]] == ",":
                            pos[0] += 1
                            continue
                        if toks[pos[0]] == ">":
                            pos[0] += 1
                            break
                        raise ValueError
            r = ["t", names[name], args]
        else:
            raise ValueError(name)
        while pos[0] < len(toks) and toks[pos[0]] == "*":
            pos[0] += 1
            r = ["ptr", r]
        return r
    try:
        r = one()
    except (ValueError, IndexError):
        return None
    return r if pos[0] == len(toks) else None


def cpp_instantiations(model, found):
    insts, finsts = [], []
    for sp in found["types"]:
        r = cpp_parse_spelling(model, sp)
        if r and r[0] == "t" and model.types[r[1]]["tparams"]:
            insts.append(["t", r[1], cpp_norm_args(model.types[r[1]]["tparams"], r[2])])
    for qual, nparams, args in found["funcs"]:
        refs0 = [cpp_parse_spelling(model, a) for a in args]
        if any(x is None for x in refs0):
            continue
        for usr, t in model.types.items():
            if t["kind"] == "enum" or t["tparams"]:
                continue
            for mm in t["methods"]:
                if (mm["tparams"] and model.plain(usr) + "::" + mm["name"] == qual
                        and len(mm["tparams"]) == len(refs0)
                        and cpp_args_fit(mm, refs0)):
                    refs = cpp_norm_args(mm["tparams"], refs0)
                    if cpp_opaque_hit(mm["tparams"], refs):
                        continue
                    if ((usr, mm["id"]), refs) not in finsts:
                        finsts.append(((usr, mm["id"]), refs))
                    for x in list(cpp_walk_t(cpp_subst(mm["ret"], refs))) + [
                            y for p in mm["params"] for y in cpp_walk_t(cpp_subst(p[0], refs))]:
                        if model.types[x[1]]["tparams"]:
                            insts.append(x)
        for f in model.functions:
            refs = cpp_norm_args(f["tparams"], refs0)
            if f["tparams"] and "::".join(f["ns"] + [f["name"]]) == qual and len(f["tparams"]) == len(refs) \
                    and not cpp_opaque_hit(f["tparams"], refs):
                finsts.append((f["id"], refs))
                for x in list(cpp_walk_t(cpp_subst(f["ret"], refs))) + [y for p in f["params"] for y in cpp_walk_t(cpp_subst(p[0], refs))]:
                    if model.types[x[1]]["tparams"]:
                        insts.append(x)
    return insts, finsts


# Inventaire clang de chaque cas (run_c_rpc), relu par le chemin direct (direct_renames) : gardé
# en MÉMOIRE du superviseur, pas relu sur disque — le serveur, sous l'UID étudiant, a tourné
# entre-temps dans le dossier du cas.
C_INVENTORIES = {}


def c_api_functions(inv):
    """Fonctions C relayables de l'inventaire (cpp_api.py, mode C) : niveau du fichier, types
    int/long/double (C_TYPES). PURE (testée). (ret, nom, types), noms validés."""
    out, seen = [], set()
    functions = inv.get("functions") if isinstance(inv, dict) else None
    for f in functions if isinstance(functions, list) else ():
        if not isinstance(f, dict) or f.get("ns") or f.get("tparams") or f.get("variadic"):
            continue
        name, ret = f.get("name"), f.get("ret")
        params = f.get("params") or []
        if not (isinstance(name, str) and C_NAME.match(name) and name != "main"
                and not name.startswith("moodit") and isinstance(ret, str) and ret in C_TYPES
                and isinstance(params, list)):
            continue
        types = [p[0] for p in params if isinstance(p, list) and len(p) == 2]
        if len(types) != len(params) or not all(isinstance(t, str) and t in C_TYPES for t in types):
            continue
        key = (name, tuple(types))
        if key not in seen:
            seen.add(key)
            out.append((ret, name, types))
    return out


C_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,200}\Z")


def cpp_without_top_level(inv, names):
    """Copie de l'inventaire sans les types et fonctions de PREMIER NIVEAU nommés `names`, ni
    les types imbriqués dans ces types. PURE (testée)."""
    inv = json.loads(json.dumps(inv))
    types = [t for t in inv.get("types") or [] if isinstance(t, dict)]
    gone = {t.get("usr") for t in types
            if not t.get("ns") and not t.get("outer") and t.get("name") in names}
    changed = True
    while changed:
        changed = False
        for t in types:
            if t.get("usr") not in gone and t.get("outer") in gone:
                gone.add(t.get("usr"))
                changed = True
    inv["types"] = [t for t in types if t.get("usr") not in gone]
    inv["functions"] = [f for f in inv.get("functions") or []
                        if not (isinstance(f, dict) and not f.get("ns") and f.get("name") in names)]
    return inv


def cpp_model_size(model):
    """(entrées, paramètres) relayés par le modèle C++ : bornés comme ailleurs
    (check_relayed_params). PURE (testée)."""
    entries = params = 0
    for f in model.functions:
        for n in f["ar"]:
            entries += 1
            params += n
    for t in model.types.values():
        if t["kind"] == "enum":
            continue
        entries += 3 + len(t["fields"])
        for e in t["methods"] + t["ctors"]:
            for n in e.get("ar", ()):
                entries += 1
                params += n
    return entries, params


def cpp_model_has_api(model):
    """Au moins une fonction, ou une classe à méthode ou à champ public. PURE (testée)."""
    return bool(model.functions) or any(
        t["kind"] != "enum" and (t["methods"] or t["fields"]) for t in model.types.values())


def inventory_expired_message(tool):
    """Inventaire de l'API du CODE SOUMIS (clang, go/types) arrivé au bout de LIST_TIMEOUT_S.
    FONCTION PURE (testée). Comme une compilation expirée, et non une panne de plateforme :
    l'outil n'analyse que le texte soumis, qui peut le ralentir à volonté (templates, imports) —
    « interrompu » lui rendait un essai. run_proc a posé EXIT_STATE.expired : execute_case en fait
    le temps limite d'un cas réel (relecture en examen, 0 en formatif). Une mort ou une sortie
    illisible reste une panne (cpp/go_inventory_aborted_message)."""
    return (STUDENT_BUILD_ERROR + " :\nl'analyse de l'API du code soumis (" + tool
            + ") a dépassé " + str(LIST_TIMEOUT_S) + " s.")


def cpp_inventory_aborted_message():
    """Inventaire clang (cpp_api.py) expiré, tué ou illisible : la plateforme, pas le code
    soumis (cf. platform_aborted). FONCTION PURE (testée)."""
    return (TOOL_ABORTED + " : l'inventaire de l'API du code soumis (clang) a dépassé "
            + str(LIST_TIMEOUT_S) + " s ou a été arrêté (machine de correction chargée). Le "
            "code soumis n'est pas en cause : la correction est à rejouer.")


def read_json_capped(path):
    """JSON d'un outil (cpp_api.py), ou None s'il est absent, tronqué ou invalide."""
    try:
        if os.path.getsize(path) > JAVAP_CAP:
            return None
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return json.loads(f.read())
    except (OSError, ValueError):
        return None


def run_c_rpc(case_dir, env, timeout_s, case_index, compiler, std, ext):
    """Notation NON FALSIFIABLE d'un cas C/C++ : harnais booléen, deux binaires, deux UID.

    Le harnais n'est plus inclus dans l'unité de compilation du code étudiant : un
    `#define printf …` ne capture plus rien, et il n'y a plus de nonce à intercepter dans ce
    processus — c'est le résiduel in-process de C/C++ qui disparaît, pas qui se détecte."""
    cpp = ext == "cpp"
    src = os.path.join(case_dir, "src")
    student_source = ""
    for ident in sorted(os.listdir(src)):
        if ident.startswith("solution."):
            with open(os.path.join(src, ident), "r", encoding="utf-8", errors="replace") as f:
                student_source = f.read()
    global STUDENT_STD_INCLUDES, STUDENT_STD_MACROS
    STUDENT_STD_INCLUDES = ""
    STUDENT_STD_MACROS = ""
    # 1. Le code soumis compilé SEUL d'abord (une fois par job, compile_student) : son échec est
    #    la seule issue sans exécution qui reste un 0 (STUDENT_BUILD_ERROR) ; tout échec APRÈS —
    #    serveur généré, noteur — va à l'enseignant (needs_review).
    lock_src_dir(case_dir)
    build_area = student_build_dir(case_dir)
    alone_src = os.path.join(build_area, "seul." + ext)
    with open(alone_src, "w", encoding="utf-8") as f:
        f.write(student_source)
    set_owner_mode(alone_src, STUDENT_UID, STUDENT_GID, 0o600)
    alone_obj = os.path.join(build_area, "seul.o")
    # `main` renommé comme dans le serveur (c_server_source) : en C++, `void main()` est une
    # erreur dure — sans le renommage, une réponse juste valait 0 ici et pas au serveur.
    code, expired = compile_student([compiler, std, "-fno-builtin",
                                     "-Dmain=__moodit_student_main", "-c", alone_src, "-o", alone_obj],
                                    build_area, student_build_env(build_area), case_dir,
                                    [alone_src], os.path.join(case_dir, "seul.out"),
                                    os.path.join(case_dir, "seul.err"), alone_obj)
    if expired or code != 0:
        return None, (STUDENT_BUILD_ERROR + " :\n"
                      + read_capped(os.path.join(case_dir, "seul.err"))[:1500])
    # 2. Inventaire de l'API par clang, sous l'UID étudiant (rien du code soumis n'y tourne).
    api_out = os.path.join(case_dir, "api.json")
    code, expired = run_proc(["python3", "-I", CPP_API, "--api", alone_src, ext], build_area,
                             student_build_env(build_area), LIST_TIMEOUT_S, api_out,
                             os.path.join(case_dir, "api.err"), preexec_student_compile)
    if expired:
        return None, inventory_expired_message("clang")
    # Échec PROPRE de l'outil (code > 0, pas un signal) : le code soumis l'a mis en échec (types
    # imbriqués hors bornes…) — à l'enseignant, pas un essai à rejouer. Tué par un signal (OOM)
    # ou sortie illisible : la plateforme (cf. platform_aborted).
    if code is not None and code > 0:
        return None, api_mismatch_message("inventaire de l'API par clang impossible :\n"
                                          + read_capped(os.path.join(case_dir, "api.err")))
    inv = read_json_capped(api_out) if code == 0 else None
    if not isinstance(inv, dict):
        return None, cpp_inventory_aborted_message()
    C_INVENTORIES[case_index] = inv
    STUDENT_STD_INCLUDES = student_std_includes(
        student_source, [n for n in (inv.get("include_lines") or ()) if isinstance(n, int)])
    STUDENT_STD_MACROS = student_feature_macros(student_source)
    harness = harness_rpc_body(case_dir) or ""
    if cpp:
        model = CppModel(json.loads(json.dumps(inv)))
        entries, params = cpp_model_size(model)
        check_relayed_params(extra=params, extra_entries=entries)
        if not cpp_model_has_api(model):
            return None, ("Aucune fonction ni classe exploitable dans le code soumis (types "
                          "acceptés : scalaires, std::string, const char *, classes, templates "
                          "et enums du code soumis).")
        derived = cpp_harness_derived(model, harness)
        if derived:
            return None, cpp_harness_derived_message(derived)
        statics = cpp_harness_static_objects(model, harness)
        if statics:
            return None, cpp_static_objects_message(statics)
        global_functions = [f["name"] for f in model.functions if not f["ns"]]
        global_classes = [t["name"] for t in model.types.values() if not t["ns"] and not t["outer"]]
        # Relais INEXACT qu'emploie le harnais (pointeur vers un scalaire passé ou rendu,
        # référence vers un scalaire rendue) : ses réussites sont contre-vérifiées.
        if cpp_inexact_relays(model, harness):
            EXIT_STATE.verify_pass = True
        # Recherche de nom que les bouchons ne reproduisent pas : fonction AMIE (trouvée par ADL
        # au vrai C++, absente du noteur), `using` dans un espace nommé, `using namespace` d'un
        # espace soumis (le `using ::f;` de bloc du noteur masque la directive), surcharge NON
        # publique (le vrai C++ la choisit puis refuse l'accès) — `f(p, 1)` liait une autre
        # surcharge et un code faux réussissait : réussites contre-vérifiées.
        # Opérateur ou conversion non publics : le harnais ne les NOMME pas (`m == 3`). Hiérarchie
        # NON polymorphe : les bouchons, eux, le sont toujours (base virtuelle ::moodit::Objet) —
        # `delete` par la base, `typeid`, `dynamic_cast` passaient sans destructeur virtuel.
        risks = inv.get("lookup_risks") if isinstance(inv.get("lookup_risks"), dict) else {}
        nonpublic = [n for n in itertools.islice(itertools.chain(
            risks.get("nonpublic") or (), risks.get("dropped") or ()), 2 * CPP_MAX_RISK_NAMES)
                     if isinstance(n, str)]
        if (risks.get("friend") is True or risks.get("ns_using") is True or model.usings
                or any(n.startswith("operator") or harness_mentions(harness, n) for n in nonpublic)
                or any(n.startswith("operator") or harness_mentions(harness, n)
                       for n in sorted(model.qual_pairs))
                or cpp_plain_hierarchy(model)
                or any(t.get("odd_special") for t in model.types.values())
                or cpp_move_inexact(model)
                or cpp_qualified_calls(model, harness)
                or any(harness_mentions(harness, n) for n in CPP_SEMANTIC_TRIGGERS)
                or re.search(r"\bstd\s*::\s*(is|has)_\w+", harness)):
            EXIT_STATE.verify_pass = True
    else:
        model, methods = None, c_api_functions(inv)
        check_relayed_params(methods)
        if not methods:
            return None, ("Aucune fonction exploitable dans le code soumis (types acceptés : int, "
                          "long, double).")
        global_functions, global_classes = [ident for _, ident, _ in methods], []
    # 3. Noms que le HARNAIS emploie parmi ceux que le noteur déclare au niveau global : sondés
    #    contre les en-têtes du noteur (une `fabs` soumise y prendrait la place de l'outil).
    #    Les noms RÉSERVÉS AU COMPILATEUR (`__…`, `_Majuscule`…), écartés du modèle C++
    #    (cpp_name_ok), sont refusés avec un message qui les nomme plutôt que « le harnais ne
    #    compile pas » : l'inventaire brut les donne.
    raw = [x.get("name") for x in (inv.get("functions") or []) + (inv.get("types") or [])
           if isinstance(x, dict) and not x.get("ns") and isinstance(x.get("name"), str)]
    harness_names = [n for n in dict.fromkeys(raw + global_functions + global_classes)
                     if harness_mentions(harness, n)]
    classes = {n for n in global_classes if n in harness_names}
    refusal = c_implementation_refusal(harness_names, ext == "cpp", classes)
    if refusal:
        return None, refusal
    # UNE échéance pour les sondes du cas (budget C_PROBE_BUDGET_S de DockerEvaluator).
    probe_deadline = time.monotonic() + C_PROBE_BUDGET_S
    reserved = c_reserved_names(harness_names, compiler, std, case_dir, env, classes,
                                deadline=probe_deadline)
    if reserved:
        return None, reserved_name_message(
            reserved, "la bibliothèque standard (%s)" % ", ".join(c_harness_headers(ext == "cpp")),
            classes)
    if cpp and classes:
        # CLASSE soumise employée par le harnais qui porte le nom d'une FONCTION d'un en-tête
        # soumis (`struct clock` avec <iostream>) : le vrai programme compile (`struct clock c;`),
        # mais un bouchon `::clock` désigne la fonction — serveur et noteur ne compilent pas.
        # Sondée AVEC les en-têtes soumis : notation isolée impossible, relecture.
        clash = c_reserved_names(sorted(classes), compiler, std, case_dir, env, classes,
                                 deadline=probe_deadline, student=True)
        if clash:
            return None, cpp_class_clash_message(clash)
    if cpp:
        # Noms de premier niveau que le harnais n'emploie PAS mais que les en-têtes du noteur
        # déclarent (`class remove` d'aide, contre remove() de <stdio.h>) : leur bouchon ne
        # compilerait pas dans le noteur. Écartés du modèle (le harnais ne les nomme pas ; une
        # entrée qui s'en sert est écartée avec eux), jamais refusés.
        others = [n for n in dict.fromkeys(global_functions + global_classes)
                  if n not in harness_names and cpp_name_ok(n)]
        hidden = set(c_reserved_names(others, compiler, std, case_dir, env,
                                      {n for n in global_classes if n in others},
                                      deadline=probe_deadline, student=True)) if others else set()
        if hidden:
            model = CppModel(cpp_without_top_level(inv, hidden))
    else:
        return c_rpc_pair(case_dir, env, timeout_s, case_index, compiler, std, student_source,
                          harness, methods)
    # 4. Instanciations de templates qu'emploie le harnais : clang lit un premier noteur (sans
    #    nonce), dans le dossier privé du noteur.
    private = grader_private_dir(case_dir)
    discover_src = os.path.join(private, "decouverte.cpp")
    write_private(discover_src, cpp_grader_source(model, harness, "0"))
    found_out = os.path.join(private, "decouverte.json")
    code, expired = run_proc(["python3", "-I", CPP_API, "--discover", discover_src], private,
                             grader_build_env(case_dir, env), LIST_TIMEOUT_S, found_out,
                             os.path.join(private, "decouverte.err"), preexec_compile)
    found = read_json_capped(found_out) if not expired and code == 0 else None
    if found is None:
        return None, cpp_inventory_aborted_message()
    insts, finsts = cpp_instantiations(model, found)
    return c_rpc_pair(case_dir, env, timeout_s, case_index, compiler, std, student_source,
                      harness, None, model=model, insts=insts, finsts=finsts)


def cpp_stub_move_nothrow(t):
    """Le déplacement du bouchon est-il `noexcept` ? PURE (testée). Celui du VRAI type
    (`std::is_nothrow_move_constructible_v`, lu par clang : entrée "nt" de cpp_api) —
    std::vector déplace à la réallocation seulement s'il l'est, sinon il copie ; un déplacement
    faux `noexcept`, ou une copie fausse sous un déplacement implicite non noexcept,
    RÉUSSISSAIT au noteur. Trait inconnu (template, type privé) : noexcept, et cpp_move_inexact
    fait contre-vérifier les réussites."""
    return t.get("nt") is not False


def cpp_move_inexact(model):
    """Réussite à contre-vérifier : un type soumis dont le trait `noexcept` du déplacement est
    inconnu (template de classe, type inaccessible, lecture impossible). PURE (testée)."""
    return any(t.get("nt") not in (True, False) for t in model.types.values())


def cpp_class_clash_message(names):
    """Relecture d'une classe soumise, employée par le harnais, homonyme d'une fonction d'un
    en-tête que le code soumis inclut. PURE (testée)."""
    return ("Notation isolée impossible : la ou les classes soumises %s portent le nom d'une "
            "fonction d'un en-tête inclus par le code soumis ; la notation isolée ne peut pas les "
            "nommer (`::nom` désigne la fonction). La réponse est à relire."
            % ", ".join(sorted(names)))


def cpp_harness_derived(model, harness):
    """Classes soumises que le HARNAIS dérive (`struct D : B { int f() const override … }`).
    FONCTION PURE (testée). Les redéfinitions de `D` vivent dans le noteur : le code soumis, dans
    l'autre processus, ne peut pas les appeler — et les relais du bouchon ne sont pas virtuels
    (`override` ne compilait pas : « le harnais ne compile pas », pris à la publication pour un
    harnais cassé)."""
    names = {t["name"] for t in model.types.values() if t["kind"] != "enum"}
    text = blank_code(harness)
    found = set()
    for m in re.finditer(r"\b(?:struct|class)\s+\w+\s*(?:final\s*)?:(?!:)([^{;]*)\{", text):
        found |= {n for n in re.findall(r"\b\w+\b", m.group(1)) if n in names}
    return sorted(found)


def cpp_harness_static_objects(model, harness):
    """Membres STATIQUES de type objet que le harnais nomme (`Out::shared.get()`). FONCTION PURE
    (testée). Le bouchon les relaie en ChampStatique, qui n'expose que la valeur : le harnais ne
    compilait pas, et la sonde de publication y voyait un harnais cassé."""
    return sorted({f["name"] for t in model.types.values() if t["kind"] != "enum"
                   for f in t["fields"] if f.get("static") and cpp_subobject(model, f["type"])
                   and harness_mentions(harness, f["name"])})


def cpp_static_objects_message(names):
    """Message d'un harnais qui emploie un membre statique objet : à relire. PURE."""
    return ("Notation isolée impossible : le harnais emploie le ou les membres statiques de type "
            "objet %s, que la notation isolée ne relaie pas ; la réponse est à relire."
            % ", ".join("`%s`" % n for n in names))


def cpp_qualified_calls(model, harness):
    """Classes soumises nommées en QUALIFICATION d'un appel de membre (`d.B::f()`,
    `p->A::g()`). FONCTION PURE (testée). L'appel qualifié n'est pas virtuel en vrai C++ ; le
    serveur, lui, appelle virtuellement (le fil ne porte que « type, méthode ») — un code faux
    réussissait. Réussites contre-vérifiées."""
    names = {t["name"] for t in model.types.values() if t["kind"] != "enum"}
    found = set()
    for m in re.finditer(r"(?:\.|->)\s*((?:\w+\s*(?:<[^;{}()]*>)?\s*::\s*)+)~?\w+",
                         blank_code(harness)):
        found |= {n for n in re.findall(r"\b\w+\b", m.group(1)) if n in names}
    return sorted(found)


def cpp_harness_derived_message(names):
    """Message d'un harnais qui dérive une classe soumise : à relire (jamais « harnais cassé »,
    jamais un 0). PURE."""
    return ("Notation isolée impossible : le harnais dérive la ou les classes soumises %s. Les "
            "redéfinitions d'une classe du harnais ne peuvent pas être appelées par le code "
            "soumis, qui s'exécute dans un autre processus ; la réponse est à relire."
            % ", ".join("`%s`" % n for n in names))


def c_rpc_pair(case_dir, env, timeout_s, case_index, compiler, std, student_source, harness,
               methods, model=None, insts=(), finsts=()):
    """Serveur et noteur C (`methods`) ou C++ (`model`) : génération, compilation des deux
    programmes, symboles liés, puis la paire."""
    cpp = model is not None
    ext = "cpp" if cpp else "c"
    methods_used = [m for m in methods or () if harness_mentions(harness, m[1])]
    lock_src_dir(case_dir)
    build_area = student_build_dir(case_dir)
    student_src = os.path.join(build_area, "etu." + ext)
    private = grader_private_dir(case_dir)      # hors de la vue du code soumis (GRADER_PRIVATE)
    grader_src = os.path.join(private, "noteur." + ext)
    with open(student_src, "w", encoding="utf-8") as f:
        f.write(cpp_server_source(model, student_source, insts, finsts) if cpp
                else c_server_source(methods, student_source))
    set_owner_mode(student_src, STUDENT_UID, STUDENT_GID, 0o600)
    nonce = TOKENS.get(case_index) or ""
    write_private(grader_src, cpp_grader_source(model, harness, nonce, insts) if cpp
                  else c_grader_source(methods_used, harness, nonce))
    student_bin = os.path.join(build_area, "etu_bin")
    grader_bin = os.path.join(private, "noteur_bin")
    # Le code soumis est compile SOUS L'UID ETUDIANT, dans un chantier qui ne contient que
    # lui : compile par root a cote du noteur, un `.incbin`/`#include` embarquait harnais et
    # nonce dans le binaire note. Le noteur, lui, reste compile par root — aucune ligne
    # etudiante n'y entre.
    for source, out_value, label, cwd_c, env_c, preexec_c in (
            (student_src, student_bin, "code soumis", build_area, student_build_env(build_area),
             preexec_student_compile),
            (grader_src, grader_bin, "harnais", private, grader_build_env(case_dir, env),
             preexec_compile)):
        # -fno-builtin : `abs`, `sqrt`… sont des fonctions INTEGREES de gcc, calculees a la
        # compilation (abs(-5) devient 5) sans appeler la fonction notee du meme nom — une
        # reponse fausse passait. Les deux programmes, pour que chacun appelle la vraie.
        cmd = [compiler, std, "-O1", "-fno-builtin", source, "-o", out_value, "-lm"]
        # Sorties du NOTEUR dans son dossier privé (cf. GRADER_PRIVATE).
        out_dir = case_dir if label == "code soumis" else private
        outputs = (os.path.join(out_dir, "cc.out"), os.path.join(out_dir, "cc.err"))
        if label == "harnais":
            require_box_room()  # la compilation soumise (et nm) a pu remplir /box
        if label == "code soumis":
            code, expired = compile_student(cmd, cwd_c, env_c, case_dir, [source], *outputs,
                                            out_value)
        else:
            code, expired = run_proc(cmd, cwd_c, env_c, COMPILE_TIMEOUT_S, *outputs, preexec_c)
        if expired or code != 0:
            stderr_text = read_capped(outputs[1])
            if label == "harnais":
                return None, grader_build_failure(expired, code, "contre le code soumis",
                                                  stderr_text)
            # Le code soumis compile SEUL (run_c_rpc) : c'est le serveur généré depuis l'API
            # qui ne compile pas — à revoir, jamais un 0. Expirée, la compilation garde son
            # traitement (timed_out, cause non concluante).
            # Expirée : même traitement qu'un code soumis trop long à l'exécution (timed_out,
            # execute_case), PAS « interrompu » — cette compilation contient le code soumis, qui
            # peut la faire durer (compilé seul juste sous le délai) : une interruption sans
            # note lui offrirait des essais gratuits (cf. platform_aborted).
            if expired:
                return None, STUDENT_BUILD_ERROR + " :\n" + stderr_text[:1500]
            return None, api_mismatch_message(stderr_text)
        if label == "code soumis":
            # Symboles de la libc redéfinis par le code soumis, lus sur le BINAIRE (cf.
            # c_binary_linked_symbols). nm tourne sous l'UID étudiant, comme la compilation.
            nm_out = os.path.join(case_dir, "nm.out")
            code, expired = run_aux_proc(["nm", "--defined-only", out_value], cwd_c, env_c,
                                         NM_TIMEOUT_S, nm_out, os.path.join(case_dir, "nm.err"),
                                         preexec_c)
            linked = c_binary_linked_symbols(code, expired, nm_out)
            if linked:
                return None, c_linked_symbols_message(linked)

    return finish_rpc_pair(case_dir, env, timeout_s, case_index,
                           grader_src, grader_bin, student_src, student_bin)


# Caches Go du NOTEUR déjà chauds (bibliothèque standard compilée par une compilation réussie)
# dans ce job : à partir de là, chaque compilation du noteur n'y laisse rien (cf. run_go_rpc).
GO_GRADER_CACHE_WARM = {}


def grader_cache_warm_after(code, expired):
    """La compilation du noteur a-t-elle laissé un cache CHAUD (bibliothèque standard complète) ?
    FONCTION PURE (testée). Seulement si elle a RÉUSSI : marqué chaud après une compilation
    tuée ou expirée, à moitié faite, le cache verrait retirer à chaque cas les paquets standard
    compilés ensuite (drop_new_cache_files) — bibliothèque standard recompilée à chaque cas,
    budget épuisé."""
    return code == 0 and not expired


def go_cache_files(root):
    """Fichiers présents sous `root` (chemins relatifs), sans suivre de lien. Testée."""
    if not root:
        return set()
    return {os.path.relpath(os.path.join(folder, name), root)
            for folder, _dirs, files in walk_tree(root) for name in files}


def drop_new_cache_files(root, before):
    """Retire de `root` les fichiers absents de `before` : les entrées que la dernière
    compilation du noteur a ajoutées (son paquet, son édition de liens). Le cache de Go est
    adressé par contenu et tolère une entrée absente — elle serait simplement recompilée ; une
    paire action/sortie ajoutée ensemble part ensemble. Testée."""
    if not root or before is None:
        return
    for relative in go_cache_files(root) - before:
        try:
            os.unlink(os.path.join(root, relative))
        except OSError:
            pass


def go_inventory_aborted_message():
    """Inventaire go/types (go_api) expiré, tué ou illisible : la plateforme, pas le code soumis
    (cf. platform_aborted). FONCTION PURE (testée)."""
    return (TOOL_ABORTED + " : l'inventaire de l'API du code soumis (go/types) a dépassé "
            + str(LIST_TIMEOUT_S) + " s ou a été arrêté (machine de correction chargée). Le "
            "code soumis n'est pas en cause : la correction est à rejouer.")


def go_harness_locals_message(found):
    """Générique du code soumis instancié avec un type DÉCLARÉ DANS LE HARNAIS (`Pile[paire]`) :
    le serveur, qui ne voit pas le harnais, ne peut pas l'instancier. FONCTION PURE (testée).
    Message au prof (relecture), jamais imputé au code soumis ; None s'il n'y en a pas."""
    names = [n for n in (found.get("locals") or []) if isinstance(n, str) and GO_NAME.fullmatch(n)]
    if not names:
        return None
    return ("Le harnais instancie un générique du code soumis avec un type qu'il déclare "
            "lui-même (" + ", ".join("`%s`" % n for n in names[:8]) + ") : le code soumis ne le "
            "connaît pas. Employer un type du code soumis ou de la bibliothèque standard.")


def go_excluded_message():
    """Code soumis écarté de la compilation Go. FONCTION PURE (testée)."""
    return (STUDENT_BUILD_ERROR + " :\nle fichier soumis est écarté de la compilation (contrainte "
            "`//go:build`, ou `import \"C\"` : cgo est désactivé). Retirez-la.")


def go_refusal(model, harness):
    """Refus avant génération, ou None. FONCTION PURE (testée).

    Le noteur déclare les MÊMES noms de premier niveau que le code soumis (miroirs, bouchons).
    Sont refusés : un nom de TYPE prédéclaré redéclaré (`type int …`, le code généré écrit ses
    signatures avec eux), un autre identifiant prédéclaré que le HARNAIS emploie (`func max`
    soumise : le harnais qui compte sur l'intégrée serait détourné), un nom qu'un paquet du
    harnais porte et que le harnais emploie (`var strings`), et un nom `moodit…`, réservé au code
    généré."""
    reserved = [n for n in model.top_names if n in GO_PREDECLARED_TYPES
                or (n in GO_PREDECLARED and harness_mentions(harness, n))]
    if reserved:
        return go_predeclared_message(reserved)
    packages = [n for n in model.top_names
                if n in GO_HARNESS_PACKAGES and harness_mentions(harness, n)]
    if packages:
        return go_package_message(packages)
    ours = [n for n in model.top_names if n.lower().startswith("moodit")]
    if ours:
        return reserved_name_message(ours, "le programme de correction", neutral=True,
                                     recipient="programme de correction")
    return None


def go_write_module(directory, module, files, private=True):
    """Module Go : go.mod, fichiers générés, runtime moodit_rt (go_rt.go). `private` : écrits
    par write_private (module du noteur) ; sinon simplement écrits (module de l'étudiant, cédé
    ensuite par chown_tree)."""
    with open(GO_RT, "r", encoding="utf-8") as f:
        runtime = f.read()
    rt_dir = os.path.join(directory, "moodit_rt")
    os.makedirs(rt_dir, exist_ok=True)
    texts = dict(files)
    texts["go.mod"] = "module %s\n\ngo 1.23\n" % module
    for name, text in texts.items():
        path = os.path.join(directory, name)
        if private:
            write_private(path, text)
        else:
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
    rt_path = os.path.join(rt_dir, "rt.go")
    if private:
        write_private(rt_path, runtime)
    else:
        with open(rt_path, "w", encoding="utf-8") as f:
            f.write(runtime)


def run_go_rpc(case_dir, env, timeout_s, case_index):
    """Notation NON FALSIFIABLE d'un cas Go : harnais booléen, deux binaires, deux UID.

    API lue par go/types (go_api.go) dans le code soumis : le noteur en déclare les miroirs
    (mêmes types, mêmes champs, mêmes génériques), dont chaque méthode et chaque fonction est un
    bouchon ; le serveur, dans le paquet du code soumis, n'est qu'une table d'entrées. Valeurs,
    pointeurs, slices et maps voyagent par le runtime moodit_rt (go_rt.go)."""
    src = os.path.join(case_dir, "src")
    student_mod = os.path.join(case_dir, "etu")
    # Module, binaire et sorties de compilation du noteur : dans son dossier privé, hors de la
    # vue du code soumis (cf. GRADER_PRIVATE).
    private = grader_private_dir(case_dir)
    grader_src_dir = os.path.join(private, "noteur")
    for d in (student_mod, grader_src_dir):
        os.makedirs(d, exist_ok=True)

    student_source = ""
    for ident in sorted(os.listdir(src)):
        if ident.endswith(".go") and ident != "go.mod":
            with open(os.path.join(src, ident), "r", encoding="utf-8", errors="replace") as f:
                body_text = f.read()
            if "__MOODIT_HARNAIS__" not in body_text and "_test.go" not in ident:
                student_source = body_text
    # 1. Le code soumis compilé SEUL d'abord (cf. run_c_rpc) : son `main` retiré comme dans le
    #    serveur, un `main` vide à la place (`go build` exige un main dans le paquet main).
    lock_src_dir(case_dir)
    build_area = student_build_dir(case_dir)
    alone_mod = os.path.join(case_dir, "etu_seul")
    os.makedirs(alone_mod, exist_ok=True)
    for name, text in (("go.mod", "module moodit_seul\n\ngo 1.23\n"),
                       ("solution.go", go_student_without_main(student_source)),
                       ("zz_moodit_main.go", "package main\n\nfunc main() {}\n")):
        with open(os.path.join(alone_mod, name), "w", encoding="utf-8") as f:
            f.write(text)
    chown_tree(alone_mod, STUDENT_UID, STUDENT_GID)
    os.chmod(alone_mod, 0o700)
    alone_bin = os.path.join(alone_mod, "seul_bin")
    code, expired = compile_student(
        ["go", "build", "-o", alone_bin, "."], alone_mod, student_build_env(build_area), case_dir,
        [os.path.join(alone_mod, name) for name in ("go.mod", "solution.go", "zz_moodit_main.go")],
        os.path.join(case_dir, "seul.out"), os.path.join(case_dir, "seul.err"), alone_bin)
    if expired or code != 0:
        return None, (STUDENT_BUILD_ERROR + " :\n"
                      + read_capped(os.path.join(case_dir, "seul.err"))[:1500])
    # 2. Inventaire go/types, sous l'UID étudiant (rien du code soumis n'y tourne : go/types
    #    analyse le texte, sans le compiler ni le lancer).
    api_out = os.path.join(case_dir, "api.json")
    code, expired = run_proc([GO_API, "--api", alone_mod], build_area,
                             student_build_env(build_area), LIST_TIMEOUT_S, api_out,
                             os.path.join(case_dir, "api.err"), preexec_student_compile)
    if expired:
        return None, inventory_expired_message("go/types")
    inv = read_json_capped(api_out) if code == 0 else None
    # Erreur de typage alors que le code compile seul : l'outil s'est trompé d'environnement
    # (bibliothèque standard introuvable…), son inventaire n'est pas fiable — à rejouer.
    if not isinstance(inv, dict) or inv.get("errors"):
        return None, go_inventory_aborted_message()
    # Fichier soumis écarté par `go build` (contrainte `//go:build`, `import "C"` avec cgo
    # coupé) : le `main` vide compilait seul, sans une ligne du code soumis.
    if "solution.go" in (inv.get("excluded") or []):
        return None, go_excluded_message()
    model = GoModel(inv)
    check_relayed_params(
        extra=sum(len(f["params"]) for f in model.functions)
        + sum(len(m["params"]) for t in model.types for m in t["methods"]),
        extra_entries=len(model.functions) + sum(len(t["methods"]) for t in model.types))
    if not model.has_api():
        return None, ("Aucune fonction ni méthode exploitable dans le code soumis.")
    harness = harness_rpc_body(case_dir) or ""
    refusal = go_refusal(model, harness)
    if refusal:
        return None, refusal
    # TOUTE réussite Go est contre-vérifiée par le chemin direct : le code soumis peut garder un
    # objet du harnais hors de portée du parcours du serveur — fermeture, canal, goroutine,
    # `unsafe`/`uintptr`, conversion vers un autre type de même mémoire (`(*[2]int)(s[1:3])`),
    # fermeture derrière une `error` — et une écriture qu'il y fait plus tard ne revient pas au
    # noteur. Chaque règle d'opacité laissait une forme suivante (revues #246) ; un échec étant
    # déjà contre-vérifié, le coût par cas est celui que le mur compte déjà (crossCheckMs). Un
    # harnais qui attrape une panique y passe aussi (message relayé, pas la valeur d'origine).
    EXIT_STATE.verify_pass = True
    # 3. Instanciations des génériques qu'emploie le harnais : go/types lit un premier noteur
    #    (sans nonce ni runtime), dans le dossier privé du noteur.
    discover_dir = os.path.join(private, "decouverte")
    os.makedirs(discover_dir, exist_ok=True)
    discover_src = os.path.join(discover_dir, "noteur.go")
    write_private(discover_src, go_grader_text(model, harness, "0", discover=True))
    found_out = os.path.join(private, "decouverte.json")
    code, expired = run_proc([GO_API, "--discover", discover_src], private,
                             grader_build_env(case_dir, env), LIST_TIMEOUT_S, found_out,
                             os.path.join(private, "decouverte.err"), preexec_compile)
    found = read_json_capped(found_out) if not expired and code == 0 else None
    if not isinstance(found, dict):
        return None, go_inventory_aborted_message()
    locals_ = go_harness_locals_message(found)
    if locals_:
        return None, locals_
    insts, finsts = go_instantiations(model, found)

    # 4. Deux modules Go indépendants : le harnais n'est NI compilé avec le code étudiant, NI
    #    présent dans l'arborescence que son processus peut lire.
    go_write_module(student_mod, "moodit_etu",
                    [("solution.go", go_student_without_main(student_source)),
                     ("serveur.go", go_server_text(model, insts, finsts,
                                                   go_synced_vars(model, harness)))], private=False)
    go_write_module(grader_src_dir, "moodit_noteur",
                    [("noteur.go", go_grader_text(model, harness, TOKENS.get(case_index) or "",
                                                  insts))])
    os.chmod(grader_src_dir, 0o700)

    # Le module ETUDIANT lui appartient, et son build tourne sous SON UID avec CGO coupe : en
    # root avec cgo actif (la parade du Dockerfile etait perdue par le env= de Popen), un
    # preambule cgo embarquait ../noteur/noteur.go — harnais et nonce — dans le binaire note.
    lock_src_dir(case_dir)
    chown_tree(student_mod, STUDENT_UID, STUDENT_GID)
    os.chmod(student_mod, 0o700)
    student_bin = os.path.join(student_mod, "etu_bin")
    grader_bin = os.path.join(private, "noteur_bin")
    for directory, out_value, label, env_c, preexec_c in (
            (student_mod, student_bin, "code soumis", student_build_env(build_area), None),
            (grader_src_dir, grader_bin, "harnais", grader_build_env(case_dir, env),
             preexec_compile)):
        cmd = ["go", "build", "-o", out_value, "."]
        out_dir = case_dir if label == "code soumis" else private
        outputs = (os.path.join(out_dir, "cc.out"), os.path.join(out_dir, "cc.err"))
        if label == "harnais":
            require_box_room()  # la compilation soumise (binaire, cache) a pu remplir /box
        if label == "code soumis":
            code, expired = compile_student(
                cmd, directory, env_c, case_dir,
                [os.path.join(student_mod, name) for name in
                 ("go.mod", "solution.go", "serveur.go", os.path.join("moodit_rt", "rt.go"))],
                *outputs, out_value)
        else:
            # Cache du NOTEUR, partagé par les cas : seule la bibliothèque standard y sert d'un
            # cas à l'autre ; le paquet du noteur (nonce et harnais différents) y ajoutait ses
            # entrées à chaque cas — jusqu'à 13,6 Mo par cas mesurés sous les bornes, soit plus
            # que /box sur une question à beaucoup de cas : cas suivants sautés pour « espace »,
            # imputés à l'étudiant. Une fois le cache chaud, ce que la compilation ajoute est retiré.
            grader_cache = env_c.get("GOCACHE")
            warm = GO_GRADER_CACHE_WARM.get(grader_cache, False)
            before = go_cache_files(grader_cache) if warm else None
            code, expired = run_proc(cmd, directory, env_c, COMPILE_TIMEOUT_S, *outputs, preexec_c)
            if warm:
                drop_new_cache_files(grader_cache, before)
            elif grader_cache and grader_cache_warm_after(code, expired):
                GO_GRADER_CACHE_WARM[grader_cache] = True
        if expired or code != 0:
            stderr_text = read_capped(outputs[1])
            if label == "harnais":
                return None, grader_build_failure(expired, code, "contre le code soumis",
                                                  stderr_text)
            # Le code soumis compile seul : c'est le serveur généré qui ne compile pas.
            # Expirée : même traitement qu'un code soumis trop long à l'exécution (timed_out,
            # execute_case), PAS « interrompu » — cette compilation contient le code soumis, qui
            # peut la faire durer (compilé seul juste sous le délai) : une interruption sans
            # note lui offrirait des essais gratuits (cf. platform_aborted).
            if expired:
                return None, STUDENT_BUILD_ERROR + " :\n" + stderr_text[:1500]
            return None, api_mismatch_message(stderr_text)

    return finish_rpc_pair(case_dir, env, timeout_s, case_index,
                           grader_src_dir, grader_bin, student_mod, student_bin)


RUNNERS = {
    "c": run_c,
    "cpp": run_cpp,
    "java": run_java,
    "csharp": run_csharp,
    "go": run_go,
    "rust": run_rust,
}


def substitute_placeholders(case_dir, mapping):
    """Remplace les gabarits des canaris (__MOODIT_A__/__MOODIT_B__) dans les sources du cas
    par les valeurs tirées au sort. Le NONCE, lui, ne passe jamais par une source."""
    for root, _, files in walk_tree(os.path.join(case_dir, "src")):
        for name in files:
            # Le HARNAIS seulement : le fichier etudiant n'est jamais reecrit (defense en
            # profondeur — un code contenant __MOODIT_ est deja refuse en amont).
            if not name.startswith("harnais_rpc."):
                continue
            path = os.path.join(root, name)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    content = f.read()
            except (OSError, UnicodeDecodeError):
                continue
            if any(key in content for key in mapping):
                for key, value in mapping.items():
                    content = content.replace(key, value)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(content)


# ──────────── CONTRE-VÉRIFICATION DIRECTE : un 0 n'est mis que si deux chemins l'accordent ────────────
#
# Le chemin RPC appelle le code soumis par un PONT (bouchons, transport des valeurs, objets à
# poignée ou reconstruits depuis leurs champs). Un défaut du pont fait tourner le harnais sur une
# valeur déformée : il rend faux, et le 0 a l'air légitime (champ Go ajouté perdu entre deux
# appels, revue #246). La relecture ne le rattrapait pas : le harnais avait tourné.
#
# D'où un SECOND chemin, sans pont : sur un cas RÉEL en échec (jamais un canari, jamais un cas
# interrompu), le harnais est recompilé AVEC le code soumis, comme avant #116, et appelé
# directement. Le 0 ne reste que s'il y rend FAUX ; s'il rend vrai, ne compile pas, ou ne rend
# aucun verdict (plantage, délai) alors que le chemin RPC a tourné, rien n'accorde le 0 : le cas
# va à l'enseignant (cause « revoir »). Même
# règle pour la frontière : un code qui ne compile pas SEUL n'est noté 0 que s'il ne compile pas
# non plus avec le harnais (le `void main()` C++ y aurait été rattrapé sans qu'on le prévoie).
#
# Ce chemin est FALSIFIABLE (le harnais y est dans le processus étudiant) et ne sert donc
# qu'à DOUTER : son « vrai » ne fait jamais réussir un cas, il l'envoie en relecture. Seule
# exception, la réussite CONTRE-VÉRIFIÉE (ExitState.verify_pass : relais inexact C++, ou harnais
# qui attrape une erreur) : le noteur a déjà réussi, et le « vrai » direct la garde —
# un code qui forge ce « vrai » retrouve la réussite qu'il avait sans contre-vérification. Un code
# soumis qui le forge n'obtient que ce qu'il obtient déjà en ne fournissant pas l'API de l'énoncé.
# Il voit en revanche le harnais de CE cas, après son verdict RPC : aucune sortie de ce chemin ne
# remonte à l'étudiant (seul le diagnostic de compilation va à l'enseignant), et le seul canal
# restant est le choix relecture / 0, que l'enseignant voit.

DIRECT_DISAGREES = ("Contre-vérification en désaccord : appelé directement, sans le pont du "
                    "noteur, le code soumis réussit ce cas — à vérifier par l'enseignant")
DIRECT_NO_BUILD = ("Contre-vérification impossible : le chemin du noteur a tourné, mais le code "
                   "soumis ne compile pas avec le harnais appelé directement")
DIRECT_BUILD_DISAGREES = ("Contre-vérification en désaccord : le code soumis ne compile pas seul, "
                          "mais compile avec le harnais appelé directement")
# Réussite du noteur CONTRE-VÉRIFIÉE (ExitState.verify_pass : relais inexact C++, harnais qui
# attrape une erreur, toute réussite Go) que le chemin direct n'accorde pas. Le code soumis compile et le
# harnais a tourné : ni une API absente, ni un échec — à trancher par l'enseignant.
DIRECT_PASS_DISAGREES = ("Contre-vérification en désaccord : le noteur, dont le pont ne reproduit "
                         "pas exactement le code soumis (pointeur ou référence C++, erreur du "
                         "code soumis attrapée par le harnais, ou code Go, dont toute réussite "
                         "est contre-vérifiée), a réussi ce cas, mais appelé "
                         "directement le harnais rend faux — à vérifier par l'enseignant")
DIRECT_PASS_UNCONFIRMED = ("Contre-vérification inachevée : le noteur, dont le pont ne reproduit "
                           "pas exactement le code soumis, a réussi ce cas, mais le harnais appelé "
                           "directement n'a pas rendu de verdict (compilation, arrêt, plantage ou "
                           "délai) — à vérifier par l'enseignant")
DIRECT_MARK = "MOODIT_DIRECT:"
DIRECT_PASS, DIRECT_FAIL, DIRECT_NOBUILD = "reussi", "echec", "non_compile"
DIRECT_UNFINISHED = "inacheve"
# Essai du chemin direct coupé par l'échéance commune de ses compilations (pas lancé, ou expiré
# sous un délai réduit) : le programme direct n'a PAS tourné — ni « ne compile pas » (qui
# accorde le 0 d'un code qui ne compile pas seul), ni « inachevé » (qu'un marqueur d'arrêt du
# code soumis côté noteur accorde) : toujours une relecture.
DIRECT_CUT = "coupe"
# Délais de compilation que se partagent les essais du chemin direct (cf. direct_check) — miroir
# de DockerEvaluator.crossCheckMs.
DIRECT_COMPILES = 2
# Messages des NOTEURS quand le code soumis s'arrête ou refuse l'appel (stderr du noteur, relevé
# par rpc_verdict) : avec un chemin direct inachevé, les deux chemins accordent l'interruption.
STUDENT_ENDED_MARKS = ("processus etudiant termine", "appel refuse par le code soumis")
# DIRECT_CUT : aucun programme direct n'a compilé ni tourné — ni « désaccord », ni « sans verdict ».
DIRECT_CUT_REVIEW = ("Contre-vérification inachevée : la compilation du harnais appelé directement "
                     "a manqué de temps — à vérifier par l'enseignant")
DIRECT_NO_VERDICT = ("Contre-vérification inachevée : le chemin du noteur a rendu faux, mais le "
                     "harnais appelé directement n'a pas rendu de verdict (arrêt, plantage ou "
                     "délai) — à vérifier par l'enseignant")
# Langages notés par le chemin RPC (RUNNERS) qui ont une contre-vérification.
DIRECT_LANGUAGES = ("c", "cpp", "java", "csharp", "go", "rust")

# Noteur qui ne compile pas alors que le harnais compile avec le code soumis (cross_check).
GRADER_LIMIT_REVIEW = ("Notation isolée impossible : le harnais compile avec le code soumis, mais "
                       "pas contre les bouchons de la notation isolée (forme du code soumis qu'elle "
                       "ne reproduit pas) ; la réponse est à relire")


def grader_limit_message(compile_error):
    """Message de relecture d'un noteur qui ne compile pas contre un harnais JUSTE (il compile
    avec le code soumis) : le diagnostic du noteur suit, pour l'enseignant. PURE (testée)."""
    diag = compile_error.split("\n", 1)[1] if "\n" in compile_error else ""
    return GRADER_LIMIT_REVIEW + (". Diagnostic du noteur :\n" + diag if diag else ".")


def indent_body(code, prefix="    "):
    """Harnais d'un programme DIRECT, mot pour mot (harness_verbatim : `prefix` n'est plus
    appliqué, il déformait les chaînes sur plusieurs lignes). PURE."""
    return harness_verbatim(code)


C_MACRO_DEFINE = re.compile(r"^[ \t]*#[ \t]*define[ \t]+([A-Za-z_]\w*)", re.M)


def direct_c_source(student_source, harness, cpp=False, renames=()):
    """Programme DIRECT C/C++ : code soumis (main renommé, comme au serveur), en-têtes du
    harnais APRÈS lui (un en-tête que l'étudiant n'inclut pas ne lui donne rien de plus que
    seul), harnais, point d'entrée. PURE (testée).

    `renames` : noms soumis de premier niveau que le harnais ne nomme pas et qu'un en-tête du
    harnais déclare déjà — les fonctions (`int pow(int, int)`, `int abs(int)`), puis, en second
    repli, aussi les variables et les types (`int y1;` — direct_renames). Renommés le temps du
    code soumis, ils ne heurtent plus ces en-têtes ; le chemin RPC, où le harnais ne les voit
    pas, n'avait pas ce conflit, et la contre-vérification envoyait en relecture le 0 mérité."""
    headers = "".join("#include <%s>\n" % h for h in c_harness_headers(cpp))
    call = ("int moodit_r = 0;\n    try { moodit_r = moodit_harnais_direct(); } catch (...) "
            "{ moodit_r = 0; }" if cpp else "int moodit_r = moodit_harnais_direct();")
    # Macros du code soumis retirées APRÈS lui : comme dans le noteur, le harnais et ses en-têtes
    # ne les voient pas — sauf _GNU_SOURCE, que le noteur reprend aussi (STUDENT_FEATURE_MACRO). Sans cela, `#define return return 1 ||` cassait <stdlib.h> et la
    # contre-vérification n'aboutissait pas (relecture au lieu du 0 mérité).
    undefs = "".join("#undef %s\n" % name for name in dict.fromkeys(
        C_MACRO_DEFINE.findall(blank_code(student_source or "")))
        if name not in ("main", "_GNU_SOURCE"))
    renamed = "".join("#define %s __moodit_direct_%s\n" % (n, n) for n in renames)
    unrenamed = "".join("#undef %s\n" % n for n in renames)
    return ("#define main __moodit_student_main\n" + renamed + (student_source or "")
            + "\n#undef main\n" + unrenamed + undefs + headers + "#include <stdlib.h>\n"
            + "\nstatic int moodit_harnais_direct(void) {\n" + indent_body(harness) + "\n}\n\n"
            + "int main(int moodit_argc, char **moodit_argv) {\n    " + call + "\n"
            + "    fflush(stdout);\n"
            + '    printf("\\n' + DIRECT_MARK + '%s:%d\\n", moodit_argc > 1 ? moodit_argv[1] : "", '
            # Marqueur VIDÉ, puis sortie sans les destructeurs statiques ni les atexit du code
            # soumis : un destructeur qui plantait après le printf perdait la ligne encore en
            # tampon, et le « vrai » du harnais passait pour un faux.
            + "moodit_r ? 1 : 0);\n    fflush(stdout);\n    _Exit(0);\n}\n")


def direct_java_source(harness):
    """Classe DIRECTE Java, compilée avec le fichier soumis. Aucun import, comme le noteur
    (java_grader_source) : le harnais voit les mêmes noms. PURE (testée)."""
    return ("final class MooditDirect {\n"
            "    private static boolean mooditHarnais() throws java.lang.Throwable {\n"
            + indent_body(harness, "        ") + "\n    }\n\n"
            "    public static void main(java.lang.String[] a) {\n"
            "        boolean r;\n"
            "        try { r = mooditHarnais(); } catch (java.lang.Throwable t) { r = false; }\n"
            "        java.lang.System.out.flush();\n"
            '        java.lang.System.out.println();\n'
            '        java.lang.System.out.println("' + DIRECT_MARK + '" + (a.length > 0 ? a[0] : "")'
            ' + ":" + (r ? 1 : 0));\n'
            "        java.lang.System.out.flush();\n"
            "    }\n}\n")


def direct_cs_source(student_source, harness, namespaces=()):
    """Programme DIRECT C# : code soumis, puis la classe directe dans son espace de noms, qui
    importe ceux du code soumis (comme le serveur, cs_server_source). PURE (testée)."""
    usings = "".join("using %s;\n" % n for n in namespaces)
    return ((student_source or "") + "\n\nnamespace MooditDirectNs {\nusing System;\n" + usings
            + "\n" + direct_cs_class(harness) + "}\n")


def direct_cs_class(harness):
    """Classe directe C# (harnais + point d'entrée), à part ou imbriquée. PURE (testée)."""
    return ("public static class MooditDirect {\n"
            "    static bool MooditHarnais() {\n" + indent_body(harness, "        ") + "\n    }\n\n"
            "    public static int Main(string[] a) {\n"
            "        bool r;\n"
            "        try { r = MooditHarnais(); } catch (global::System.Exception) { r = false; }\n"
            "        global::System.Console.Out.Flush();\n"
            "        global::System.Console.WriteLine();\n"
            '        global::System.Console.WriteLine("' + DIRECT_MARK + '" + (a.Length > 0 ? a[0] : "")'
            ' + ":" + (r ? 1 : 0));\n'
            "        return 0;\n    }\n}\n")


# Têtes BORNÉES (linéaires, cf. test_source_analysis_is_linear) : un `[^{]*` non borné
# repartait de chaque `class` jusqu'au bout du texte.
DIRECT_TYPE_DECL = re.compile(r"\b(?:class|struct|record)[ \t\r\n]{1,40}([A-Za-z_]\w{0,200})"
                              r"[^{;=()]{0,400}\{")
CS_NAMESPACE_BLOCK = re.compile(r"\bnamespace\s+([\w.]+)\s*\{")
CS_NAMESPACE_FILE = re.compile(r"\bnamespace\s+([\w.]+)\s*;")
JAVA_PACKAGE = re.compile(r"^[ \t]*package[ \t]+([\w.]+)[ \t]*;", re.M)


def direct_nested_source(language, student_source, harness):
    """Java/C# : code soumis avec la classe directe IMBRIQUÉE dans le premier type de premier
    niveau que le harnais nomme → (source, nom complet de la classe directe), ou None. PURE
    (testée).

    Le chemin RPC appelle les méthodes par réflexion, privées comprises ; une classe à part n'y
    a pas accès, et `static int Double(int x)` — privée par défaut en C#, l'écriture la plus
    naturelle — faisait échouer la compilation directe : relecture au lieu du 0. Une classe
    imbriquée voit les membres privés de son hôte. Repli seulement (direct_check) : la classe à
    part reste l'essai principal, qui voit aussi les `using` qu'elle ajoute."""
    src_text = student_source or ""
    blanked = blank_code(src_text)
    # Types de PREMIER NIVEAU en un passage : les déclarations viennent dans l'ordre du texte et
    # les blocs s'emboîtent, donc une déclaration est de premier niveau ssi son accolade suit la
    # fin du dernier bloc de premier niveau. Seuls ces blocs sont mesurés (block_end) : leur
    # longueur totale est celle du texte. Tester chaque déclaration contre toutes les autres, et
    # mesurer chaque bloc imbriqué, coûtait O(D²) — 11 000 `class a{}` d'un code qui ne compile
    # pas : 21 s par cas, hors de tout délai (revue #246).
    top = {}
    top_end = -1
    for m in DIRECT_TYPE_DECL.finditer(blanked):
        brace = m.end() - 1
        if brace <= top_end:
            continue
        top_end = block_end(src_text, brace)
        top.setdefault(m.group(1), (brace, top_end))
    named = list(dict.fromkeys(ident for ident in re.findall(r"[A-Za-z_]\w*",
                                                             blank_code(harness or ""))))
    candidates = [ident for ident in named if ident in top]
    if not candidates:
        return None

    def declares_private(ident):
        # Le type porte-t-il un membre `private` que le harnais nomme ? C'est lui qu'il faut
        # pour hôte : le premier type nommé (`Aide.un() && Solution.racine(16)`) laissait la
        # méthode privée de `Solution` hors de portée, et le repli échouait (relecture).
        brace, end = top[ident]
        body = blanked[brace:end]
        return any(re.search(r"\bprivate\b[^;{}=]{0,200}\b%s\s*[(;=]" % re.escape(n), body)
                   for n in named)

    host = next((ident for ident in candidates if declares_private(ident)), candidates[0])
    brace, end = top[host]
    if language == "java":
        body = "static " + direct_java_source(harness)
        package = JAVA_PACKAGE.search(blanked)
        entry = (package.group(1) + "." if package else "") + host + "$MooditDirect"
    else:
        body = direct_cs_class(harness)
        scopes = [m.group(1) for m in CS_NAMESPACE_FILE.finditer(blanked)][:1]
        scopes += [m.group(1) for m in CS_NAMESPACE_BLOCK.finditer(blanked)
                   if m.end() - 1 < brace < block_end(src_text, m.end() - 1)]
        # Type imbriqué : `Hôte+Imbriqué` pour mcs -main (« Hôte.Imbriqué » est introuvable).
        entry = ".".join(scopes + [host]) + "+MooditDirect"
    return src_text[:end] + "\n" + body + src_text[end:], entry


# Enveloppe du programme DIRECT Go, dans un paquet À PART du module direct : le fichier du
# harnais partage le paquet du code soumis, qui peut redéclarer au premier niveau les noms
# prédéclarés que le harnais n'emploie pas (`func len`, `func recover`, `var nil`) — l'enveloppe
# (rattrapage de la panique, jeton, marqueur) écrite dans ce paquet ne compilait plus, et toute
# réussite, contre-vérifiée en Go, partait en relecture. Ici, l'univers est le vrai.
GO_DIRECT_HELPER = (
    "package moodit_aide\n\nimport (\n    \"fmt\"\n    \"os\"\n)\n\n"
    # Sortie et arguments FIGÉS à l'initialisation de ce paquet, avant tout `init` du paquet
    # soumis : un `os.Stdout = os.Stderr` soumis détournait le marqueur (aucun verdict direct,
    # une relecture au lieu du 0) — comme `var sortie` de moodit_rt côté serveur. Les arguments
    # COPIÉS (`os.Args[1] = "x"` changeait le tableau partagé). Limite assumée : le fd 1 lui-même
    # (`syscall.Dup2(2, 1)`, fermeture) reste à la portée du code soumis — chemin direct
    # falsifiable, il n'en obtient qu'une relecture, comme un « 1 » forgé.
    "var sortie = os.Stdout\nvar args = append([]string(nil), os.Args...)\n\n"
    "func essai(h func() bool) (r bool) {\n"
    "    defer func() {\n        if recover() != nil {\n            r = false\n        }\n    }()\n"
    "    return h()\n}\n\n"
    "func Lance(h func() bool) {\n    tok := \"\"\n"
    "    if len(args) > 1 {\n        tok = args[1]\n    }\n"
    "    v := 0\n    if essai(h) {\n        v = 1\n    }\n"
    '    fmt.Fprintf(sortie, "\\n%s%s:%d\\n", "MOODIT_MARK_PLACEHOLDER", tok, v)\n}\n')


def direct_go_helper():
    """Paquet `moodit_aide` du module direct (GO_DIRECT_HELPER). PURE (testée)."""
    return GO_DIRECT_HELPER.replace('"MOODIT_MARK_PLACEHOLDER"', '"' + DIRECT_MARK + '"')


def direct_go_source(harness):
    """Fichier DIRECT Go, à côté du code soumis au `main` renommé (go_student_without_main).
    Paquets du harnais importés sous leur nom (GO_HARNESS_PACKAGES) SEULEMENT s'il les emploie :
    le fichier partage le paquet du code soumis, et une `var strings` ou une `func math` de
    premier niveau y entrait en conflit avec l'import (programme direct qui ne compile pas, et
    une réussite contre-vérifiée d'une réponse juste partait en relecture). Le harnais est une
    fermeture passée à l'enveloppe (direct_go_helper), qui n'emploie aucun nom du paquet soumis.
    PURE (testée)."""
    used = [p for p in ("fmt", "math", "strings") if harness_mentions(harness, p)]
    keep = {"fmt": "var _ = fmt.Sprint\n", "math": "var _ = math.Abs\n",
            "strings": "var _ = strings.Contains\n"}
    return ('package main\n\nimport (\n' + "".join('    "%s"\n' % p for p in used)
            + '    moodit_aide "moodit_direct/moodit_aide"\n)\n\n' + "".join(keep[p] for p in used)
            + "\nfunc main() {\n    moodit_aide.Lance(func() bool {\n" + indent_body(harness)
            + "\n    })\n}\n")


def direct_rust_source(student_source, harness):
    """Programme DIRECT Rust : code soumis au `main` de premier niveau renommé (rust_without_main),
    harnais, point d'entrée. PURE (testée)."""
    return (rust_without_main(student_source)
            + "\n\n#[allow(dead_code)]\nfn moodit_harnais_direct() -> bool {\n" + indent_body(harness)
            + "\n}\n\nfn main() {\n"
            "    ::std::panic::set_hook(::std::boxed::Box::new(|_| {}));\n"
            "    let moodit_r = ::std::panic::catch_unwind(moodit_harnais_direct).unwrap_or(false);\n"
            "    let moodit_tok = ::std::env::args().nth(1).unwrap_or_default();\n"
            "    use ::std::io::Write as _;\n"
            "    let _ = ::std::io::stdout().flush();\n"
            '    println!("\\n' + DIRECT_MARK + '{}:{}", moodit_tok, if moodit_r { 1 } else { 0 });\n'
            "}\n")


def direct_verdict(token, stdout_text):
    """Verdict de la DERNIÈRE ligne marquée de la sortie directe : True (réussi), False (le
    harnais a tourné et rendu faux) ou None (aucune ligne : le harnais n'a pas fini — plantage,
    expiration, lancement impossible). PURE (testée). Le code soumis peut imprimer une ligne
    lui-même : un « 1 » ne lui gagne qu'une relecture, un « 0 » ne nuit qu'à lui."""
    prefix = DIRECT_MARK + token + ":"
    marked = [l.strip() for l in (stdout_text or "").splitlines() if l.strip().startswith(prefix)]
    if not marked:
        return None
    return marked[-1] == prefix + "1"


def submitted_source(language, case_dir):
    """(nom de fichier, texte) du code soumis d'un cas, tel que le runner RPC le lit."""
    src = os.path.join(case_dir, "src")
    found = (None, "")
    for ident in sorted(os.listdir(src)):
        fpath = os.path.join(src, ident)
        if not os.path.isfile(fpath):
            continue
        with open(fpath, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        if "__MOODIT_HARNAIS__" in text:
            continue
        if language in ("c", "cpp") and ident.startswith("solution."):
            found = (ident, text)
        elif language == "csharp" and ident == "solution.cs":
            found = (ident, text)
        elif language == "rust" and ident == "solution.rs":
            found = (ident, text)
        elif language == "go" and ident.endswith(".go") and "_test.go" not in ident:
            found = (ident, text)
        elif language == "java" and ident.endswith(".java") and not ident.startswith("Moodit"):
            found = (ident, text)
    return found


def direct_plan(language, area, student_name, student_source, harness, renames=(), nested=None):
    """Fichiers à écrire et commandes (compilation, exécution) du chemin direct. PURE (testée).
    → (fichiers {chemin: texte}, cmd de compilation, cwd de compilation, artefact, cmd d'exécution
    sans le jeton)."""
    if language in ("c", "cpp"):
        ext = "cpp" if language == "cpp" else "c"
        source = os.path.join(area, "direct." + ext)
        binary = os.path.join(area, "direct_bin")
        compiler, std = ("g++", "-std=c++20") if language == "cpp" else ("gcc", "-std=gnu17")
        return ({source: direct_c_source(student_source, harness, language == "cpp", renames)},
                [compiler, std, "-O1", "-fno-builtin", source, "-o", binary, "-lm"], area, binary,
                [binary])
    if language == "rust":
        source = os.path.join(area, "direct.rs")
        binary = os.path.join(area, "direct_bin")
        return ({source: direct_rust_source(student_source, harness)},
                ["rustc", "-O", "--edition", "2021", source, "-o", binary], area, binary, [binary])
    if language == "csharp" and nested is not None:
        source = os.path.join(area, "direct.cs")
        binary = os.path.join(area, "direct.exe")
        return ({source: nested[0]}, ["mcs", "-main:" + nested[1], "-out:" + binary, source],
                area, binary, ["mono", binary])
    if language == "csharp":
        source = os.path.join(area, "direct.cs")
        binary = os.path.join(area, "direct.exe")
        return ({source: direct_cs_source(student_source, harness,
                                          cs_namespaces(cs_strip_comments(student_source)))},
                ["mcs", "-main:MooditDirectNs.MooditDirect", "-out:" + binary, source], area,
                binary, ["mono", binary])
    if language == "go":
        return ({os.path.join(area, "go.mod"): "module moodit_direct\n\ngo 1.23\n",
                 os.path.join(area, "solution.go"): go_student_without_main(student_source),
                 os.path.join(area, "zz_moodit_direct.go"): direct_go_source(harness),
                 os.path.join(area, "moodit_aide", "aide.go"): direct_go_helper()},
                ["go", "build", "-o", os.path.join(area, "direct_bin"), "."], area,
                os.path.join(area, "direct_bin"), [os.path.join(area, "direct_bin")])
    if language == "java":
        classes = os.path.join(area, "classes")
        student_file = os.path.join(area, student_name or "Solution.java")
        java_cmd = ["java", "-XX:MaxRAMPercentage=35", "--illegal-native-access=deny",
                    "--sun-misc-unsafe-memory-access=deny", "-cp", classes]
        if nested is not None:
            return ({student_file: nested[0]},
                    ["javac", "-encoding", "UTF-8", "-d", classes, student_file], area, classes,
                    java_cmd + [nested[1]])
        direct_file = os.path.join(area, "MooditDirect.java")
        return ({student_file: student_source, direct_file: direct_java_source(harness)},
                ["javac", "-encoding", "UTF-8", "-d", classes, student_file, direct_file], area,
                classes, java_cmd + ["MooditDirect"])
    raise ValueError("langage sans contre-vérification : " + language)


def direct_renames(language, inventory, harness, case_dir, env):
    """C/C++ : noms soumis de premier niveau que le harnais ne nomme pas et que ses en-têtes
    déclarent déjà — à renommer dans le programme direct (direct_c_source). → (fonctions,
    tous) : d'abord les seules fonctions, puis tout nom déclaré (variables, types…), essayé
    seulement si le premier ne compile pas — une lecture large erronée (`typedef unsigned long
    size_t;`, redéclaration permise, renommée, cassait les en-têtes du code soumis) n'est essayée
    qu'en dernier. Les noms viennent de l'inventaire clang du cas (C_INVENTORIES, cpp_api.py) :
    sans lui (code soumis qui ne compilait pas seul), rien de renommé. Les deux listes sortent
    d'UNE sonde : un groupe refusé (au-delà de C_PROBE_MAX noms) peut y entraîner une fonction
    innocente, renommée alors de façon cohérente — sans effet sur le verdict.
    Même sonde que les noms réservés du noteur (c_reserved_names, root, dossier privé du noteur,
    budget C_PROBE_BUDGET_S), UNE fois pour les deux. Une sonde interrompue ne renomme rien : le
    programme direct reste celui qui ne compilait pas (DIRECT_NOBUILD). Le harnais avait rendu
    faux en RPC : relecture, jamais un 0 (cross_check). Autres langages : ((), ())."""
    if language not in ("c", "cpp") or not isinstance(inventory, dict):
        return (), ()
    cpp = language == "cpp"
    used = set(re.findall(r"[A-Za-z_]\w*", blank_code(harness or "")))

    def names_of(key, entries):
        out = []
        for x in entries if isinstance(entries, list) else ():
            name = x.get("name") if key and isinstance(x, dict) and not x.get("ns") else (
                None if key else x)
            if isinstance(name, str) and C_NAME.match(name):
                out.append(name)
        return out
    functions = names_of(True, inventory.get("functions"))
    top = names_of(False, inventory.get("top_names"))
    types = set(names_of(False, inventory.get("top_types")))
    # Noms RÉSERVÉS À L'IMPLÉMENTATION écartés d'office : c_reserved_names les rend sans sonde.
    impl = set(c_implementation_reserved(top, cpp=cpp))
    declared = functions + [n for n in top if n not in impl]
    names = [name for name in dict.fromkeys(declared) if name != "main" and name not in used]
    if not names:
        return (), ()
    compiler, std = ("g++", "-std=c++20") if cpp else ("gcc", "-std=gnu17")
    function_names = set(functions)
    try:
        # Types et autres noms non fonctions sondés AUSSI comme structure : une `struct timeval`
        # soumise heurte celle de <sys/select.h> (que <stdlib.h> amène) en C comme en C++, et
        # `int timeval;` ne le voit pas (espace des étiquettes à part, ou masquage C++).
        found = tuple(dict.fromkeys(c_reserved_names(
            names, compiler, std, case_dir, env, (set(names) - function_names) | (types & set(names)))))
    except ToolAborted:
        return (), ()
    return tuple(n for n in found if n in function_names), found


# Erreur d'ACCÈS d'une compilation directe séparée (javac, mcs) : ligne d'erreur entière.
DIRECT_ACCESS_ERROR = {
    "java": re.compile(r": error: .*(?: has (?:private|protected) access in "
                       r"| is not public in .*; cannot be accessed from outside package)"),
    "csharp": re.compile(r"error CS0122: .* is inaccessible due to its protection level"),
}
DIRECT_ERROR_LINE = {"java": re.compile(r"^\S.*?:\d+: error: "),
                     "csharp": re.compile(r"error CS\d+:")}


def direct_access_errors_only(language, diag):
    """Le diagnostic de la classe directe SÉPARÉE ne porte-t-il QUE des erreurs d'accès (membre
    privé ou protégé) ? PURE (testée). Diagnostic coupé (1 500 caractères) : non — une erreur
    d'une autre sorte peut suivre."""
    text = diag or ""
    if language not in DIRECT_ACCESS_ERROR or len(text) >= 1500:
        return False
    errors = [l for l in text.splitlines() if DIRECT_ERROR_LINE[language].search(l)]
    return bool(errors) and all(DIRECT_ACCESS_ERROR[language].search(l) for l in errors)


def direct_check(language, case_dir, env, timeout_s, case_index, build_only=False,
                 allow_nested=True):
    """Chemin DIRECT d'un cas → (DIRECT_PASS | DIRECT_FAIL | DIRECT_UNFINISHED | DIRECT_CUT,
    None) ou (DIRECT_NOBUILD, diagnostic). DIRECT_UNFINISHED : aucun verdict lu (plantage, délai,
    lancement impossible) — rien n'accorde le 0. DIRECT_CUT : compilation coupée par l'échéance
    commune — relecture.

    Sous l'UID étudiant, dans un dossier à lui ; état de capture À PART (EXIT_STATE) : une
    expiration ou une perte ici ne doit pas se reporter sur le verdict RPC du cas."""
    global EXIT_STATE
    saved = EXIT_STATE
    EXIT_STATE = ExitState(case_index)
    try:
        harness = harness_rpc_body(case_dir) or ""
        name, student_source = submitted_source(language, case_dir)
        # Échéance COMMUNE des compilations de ce chemin : DIRECT_COMPILES délais de compilation
        # (crossCheckMs côté execution-service), quel que soit le nombre d'essais. Le repli C/C++
        # en a trois (direct, fonctions renommées, tous les noms) : la troisième ne prend que ce
        # qui reste — compter un délai de plus pour elle réduisait le budget de notation de
        # tous les cas, jusqu'au plancher d'une seconde à 47 s de temps limite.
        # Un essai COUPÉ par cette échéance (pas lancé, ou expiré sous un délai réduit) ne prouve
        # rien sur le code : DIRECT_CUT, jamais « ne compile pas » — qui, pour un code qui ne
        # compile pas seul, accordait le 0 des deux chemins.
        compile_deadline = [time.monotonic() + DIRECT_COMPILES * COMPILE_TIMEOUT_S]
        cut = [False]

        def nobuild(diag):
            return (DIRECT_CUT, None) if cut[0] else (DIRECT_NOBUILD, diag)

        def build(dirname, renames, nested=None):
            left = min(COMPILE_TIMEOUT_S, int(compile_deadline[0] - time.monotonic()))
            if left < 1:
                cut[0] = True
                return None, None, "Contre-vérification : plus de temps pour compiler le programme direct."
            # Dossier NEUF créé par root dans case_dir (root, 0755, où l'étudiant ne crée rien ;
            # os.mkdir échoue s'il existe) : le code soumis a déjà tourné dans ce cas, et work/
            # comme etu_build/ sont à lui — un lien posé là faisait écrire root (sources, droits)
            # hors du cas. Tout y est écrit AVANT d'être cédé à l'étudiant. Nom FIXE : la
            # compilation directe d'un code qui ne compile pas seul se rejoue aux cas suivants.
            area = os.path.join(case_dir, dirname)
            os.mkdir(area, 0o700)
            subdirs = {"java": ("home", "tmp", "classes"),
                       "go": ("home", "tmp", "moodit_aide")}.get(language, ("home", "tmp"))
            for sub in subdirs:
                os.mkdir(os.path.join(area, sub), 0o700)
            files, cmd, cwd, artifact, run_cmd = direct_plan(language, area, name, student_source,
                                                             harness, renames, nested)
            for fpath, text in files.items():
                with os.fdopen(os.open(fpath, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                       0o600), "w", encoding="utf-8") as f:
                    f.write(text)
            set_owner_mode_tree(area, STUDENT_UID, STUDENT_GID, 0o600, 0o700)
            out, err = (os.path.join(case_dir, dirname + "_cc.out"),
                        os.path.join(case_dir, dirname + "_cc.err"))
            code, expired = compile_student(cmd, cwd, student_build_env(area), case_dir,
                                            sorted(files), out, err, artifact,
                                            keep_artifact=False, timeout_s=left)
            diag = None
            if expired or code != 0:
                diag = (read_capped(err) or read_capped(out))[:1500]
            if expired and left < COMPILE_TIMEOUT_S:
                cut[0] = True
            return area, run_cmd, diag

        area, run_cmd, diag = build("direct", ())
        if diag is not None:
            # C/C++ : une aide soumise au nom d'une fonction d'un en-tête du harnais (`int
            # pow(int, int)` sans <math.h>) heurte ces en-têtes, que le chemin RPC ne lui montre
            # pas. Renommée le temps du code soumis, SEULEMENT en repli : posé d'emblée, le
            # #define atteignait aussi les en-têtes que le code soumis inclut lui-même (glibc
            # colle ces noms par ##), et cassait un programme qui compilait sans lui.
            # Java/C# : même repli, la classe directe imbriquée dans le type que le harnais nomme,
            # qui voit ses membres privés (direct_nested_source).
            if language in ("java", "csharp"):
                # `allow_nested=False` (noteur qui ne compile pas, cross_check) : repli imbriqué
                # SEULEMENT si la classe séparée n'a buté que sur des ACCÈS (membre privé, que
                # le noteur relaie par réflexion) — dans le type hôte, `carre(3)` non qualifié
                # compile aussi, et un harnais vraiment faux passait pour une limite des
                # bouchons (publication non bloquée).
                nested = (direct_nested_source(language, student_source, harness)
                          if allow_nested or direct_access_errors_only(language, diag) else None)
                if nested is None:
                    return nobuild(diag)
                area, run_cmd, second = build("direct_imbrique", (), nested)
                # javac ne vérifie pas le point d'entrée : un hôte mal situé (type imbriqué dans
                # une interface ou un enum) ou une insertion tombée dans un bloc de texte `"""`
                # compilent sans classe directe, et la JVM, introuvable, ne disait rien — lu
                # « faux », le 0 était confirmé sans que le harnais ait tourné.
                if (second is None and language == "java" and not os.path.isfile(
                        os.path.join(area, "classes", *nested[1].split(".")) + ".class")):
                    return nobuild(diag)
            else:
                # La sonde des noms a son propre budget (C_TOOLS_BUDGET_MS) : hors de l'échéance
                # des compilations.
                probe_start = time.monotonic()
                narrow, broad = direct_renames(language, C_INVENTORIES.get(case_index), harness,
                                               case_dir, env)
                compile_deadline[0] += time.monotonic() - probe_start
                if not broad:
                    return nobuild(diag)
                second = True
                if narrow:
                    area, run_cmd, second = build("direct_renomme", narrow)
                if second is not None and broad != narrow:
                    area, run_cmd, second = build("direct_renomme_tous", broad)
            if second is not None:
                return nobuild(diag)
        if build_only:
            return DIRECT_FAIL, None
        tmp = os.path.join(area, "tmp")
        # Jeton PROPRE au chemin direct, pas le nonce du cas : il n'a pas à être secret (ce
        # chemin ne fait que douter), et le nonce n'a rien à faire dans un argument que le code
        # soumis lit (/proc/self/cmdline).
        token = str(random.SystemRandom().randrange(10**12, 10**13))
        out_path = os.path.join(case_dir, "direct.out")
        # cwd = tmp : les sources directes (harnais compris) ne sont pas dans le dossier courant.
        run_proc(run_cmd + [token], tmp, dict(env, HOME=tmp, TMPDIR=tmp), timeout_s, out_path,
                 os.path.join(case_dir, "direct.err"), demote_student)
        event("contre_verification", case=case_index)
        verdict = direct_verdict(token, read_capped(out_path))
        if verdict is None:
            # Le harnais n'a pas rendu de verdict en direct : rien ne confirme le 0.
            return DIRECT_UNFINISHED, None
        return (DIRECT_PASS if verdict else DIRECT_FAIL), None
    finally:
        # Saturation du tmpfs du NOTEUR vue ici (sonde de renommage : ToolAborted avalé par
        # direct_renames) : panne de plateforme, reportée sur l'état du CAS pour qu'il soit
        # interrompu et rejoué (execute_case), pas mis en relecture. Le reste reste à part.
        if EXIT_STATE.grader_lost:
            saved.grader_lost = True
        EXIT_STATE = saved


def cross_check(language, case_dir, env, timeout_s, case_index, outcome, compile_error):
    """Applique la contre-vérification à l'issue RPC d'un cas RÉEL. → (outcome, compile_error).

    Ne touche qu'aux deux issues qui valent 0 sur une preuve d'un seul chemin : le harnais a
    tourné et rendu faux, ou le code soumis ne compile pas seul. Un cas interrompu (temps
    limite, signal, sortie perdue) garde son traitement : rien à confirmer."""
    if language not in DIRECT_LANGUAGES:
        return outcome, compile_error
    state = EXIT_STATE
    if state.expired or state.killed_by_signal or state.lost or state.grader_lost:
        return outcome, compile_error
    verify_pass = EXIT_STATE.verify_pass
    # /box saturé par le code soumis PENDANT l'appel RPC (fichiers, cache Go) : le chemin direct
    # ne peut plus rien écrire. Cause « espace », imputable, comme la garde d'avant-cas — et non
    # une relecture, que le code soumis obtiendrait à volonté en remplissant /box (toute réussite
    # Go est contre-vérifiée).
    space = CaseOutcome(False, BOX_FILLED_BY_RUN, ran=False, skipped=True, cause="espace")

    def direct(**kw):
        # Écriture IMPOSSIBLE des sources directes (/box rempli par le code soumis pendant le
        # RPC : ENOSPC, inodes) : le chemin direct n'a rien dit. Coupé, donc relecture — l'OSError
        # remontait à main, classée « environnement », et le 0 tombait sans l'accord des deux
        # chemins (revue #246).
        try:
            return direct_check(language, case_dir, env, timeout_s, case_index, **kw)
        except OSError as e:
            # Saturation du tmpfs du NOTEUR (sonde, sources privées) : panne de plateforme, que
            # le code soumis ne provoque pas — interrompu et rejoué (main), pas une relecture.
            if grader_fs_full(e):
                raise
            return DIRECT_CUT, ""

    if compile_error is not None and compile_error.startswith(HARNESS_BUILD_ERROR):
        # Le NOTEUR ne compile pas : harnais cassé, ou forme du code soumis que les bouchons ne
        # reproduisent pas (énumération Java employée comme type, champ d'instance, classe
        # dérivée par le harnais, membre statique objet C++…). Le harnais compilé AVEC le code
        # soumis, sans rien exécuter, tranche : s'il compile, le harnais n'est pas cassé —
        # relecture, jamais « le harnais ne compile pas », que la sonde de publication prend
        # pour une preuve ; sinon le diagnostic reste (publication bloquée sur le code de départ).
        verdict, _ = direct(build_only=True, allow_nested=False)
        if verdict == DIRECT_FAIL:
            return None, grader_limit_message(compile_error)
        return outcome, compile_error
    if compile_error is not None:
        if not compile_error.startswith(STUDENT_BUILD_ERROR):
            return outcome, compile_error
        verdict, _ = direct(build_only=True)
        if verdict == DIRECT_CUT:
            return None, DIRECT_CUT_REVIEW
        if verdict != DIRECT_NOBUILD:
            return None, DIRECT_BUILD_DISAGREES
        return outcome, compile_error
    if (outcome is not None and outcome.passed and verify_pass and outcome.ran
            and not (outcome.skipped or outcome.timed_out or outcome.killed or outcome.cause)):
        if box_exhausted():
            event("espace_sature", case=case_index)
            return space, None
        # Pont inexact (ExitState.verify_pass : relais inexact C++, harnais qui attrape une
        # erreur) : la réussite du noteur ne vaut que si le chemin direct, sémantique réelle,
        # l'accorde. Son jeton n'est pas secret : un faussaire qui l'imite garde la réussite,
        # mais une réponse honnêtement fausse (écriture perdue, plantage attrapé) ne passe plus.
        verdict, diag = direct()
        if verdict == DIRECT_PASS:
            return outcome, compile_error
        if verdict == DIRECT_FAIL:
            return None, DIRECT_PASS_DISAGREES
        if verdict == DIRECT_NOBUILD:
            # Diagnostic gardé pour l'enseignant, comme sur le chemin d'un échec (DIRECT_NO_BUILD).
            return None, DIRECT_PASS_UNCONFIRMED + " :\n" + redact_tokens(diag or "")[:1500]
        return None, DIRECT_PASS_UNCONFIRMED
    if (outcome is None or outcome.passed or not outcome.ran or outcome.skipped
            or outcome.timed_out or outcome.killed or outcome.cause):
        return outcome, compile_error
    if box_exhausted():
        event("espace_sature", case=case_index)
        return space, None
    verdict, diag = direct()
    if verdict == DIRECT_PASS:
        return None, DIRECT_DISAGREES
    if verdict == DIRECT_NOBUILD:
        return None, DIRECT_NO_BUILD + (" :\n" + diag if diag else "")
    if verdict == DIRECT_CUT:
        return None, DIRECT_CUT_REVIEW
    if verdict == DIRECT_UNFINISHED:
        # Le code soumis s'est arrêté AUSSI pendant l'appel RPC (stdout fermé, mémoire épuisée,
        # sortie forcée — message du noteur) : les deux chemins l'ont vu mourir, le 0 de
        # l'interruption reste. Sinon, rien n'accorde le 0. Le détail peut aussi reprendre le
        # stderr du code soumis (rpc_verdict, quand le noteur n'a rien dit) : un code faux qui
        # écrit lui-même ce texte ne gagne que le 0 qu'il aurait eu sans contre-vérification.
        if any(mark in (outcome.detail or "") for mark in STUDENT_ENDED_MARKS):
            return outcome, compile_error
        return None, DIRECT_NO_VERDICT
    return outcome, compile_error


def execute_case(language, case, timeout_s):
    # État de capture NEUF pour ce cas (voir ExitState : une pompe retardataire du cas
    # précédent ne doit pas désarmer la détection ici).
    global EXIT_STATE
    EXIT_STATE = ExitState(case["index"])
    case_dir = case_dir_of(case["index"])
    runner = RUNNERS[language]
    # Dossier privé du noteur (GRADER_PRIVATE) créé ICI, au même point pour un canari et un cas
    # réel, avant toute étape qui dépend du harnais : créé à la première étape qui en avait
    # besoin (sonde des noms réservés C/C++, cas réels seulement, avant le chantier du code
    # soumis), son ordre de création se lisait dans les dates.
    grader_private_dir(case_dir)
    env = base_env(case_dir)
    os.makedirs(env["HOME"], exist_ok=True)
    os.makedirs(env["TMPDIR"], exist_ok=True)
    start = time.monotonic()
    try:
        outcome, compile_error = runner(case_dir, env, timeout_s, case["index"])
    except BoxExhausted:
        # Compilation SOUMISE qui a rempli /box : comme la garde d'avant-cas, cause « espace »
        # (imputable : le cas échoue) et cas sauté (jamais une accusation de falsification).
        event("espace_sature", case=case["index"])
        outcome, compile_error = CaseOutcome(False, BOX_FILLED_BY_COMPILE, ran=False,
                                             skipped=True, cause="espace"), None
    except (SubmissionRefused, ToolAborted) as refusal:
        # Borne de l'extraction dépassée par le code soumis : un refus noté, comme ceux que
        # rendent les runners, et non l'erreur interne (502) que deviendrait l'exception. Un
        # outil expiré (ToolAborted) devient, lui, un cas interrompu (voir plus bas).
        outcome, compile_error = None, str(refusal)
    if not case.get("canary"):
        # Contre-vérification DIRECTE (cf. cross_check) : un 0 sur la preuve d'un seul chemin
        # devient une relecture si l'autre chemin n'est pas d'accord. Jamais sur un canari : son
        # harnais n'appelle pas le code soumis, il n'y a pas de pont à vérifier.
        # Pas de try/except BoxExhausted : rien sur ce chemin ne la lève (require_box_room n'y
        # est pas appelé). Une saturation de /box pendant le chemin direct reste dans SON
        # ExitState et donne une relecture ; celle du tmpfs du NOTEUR (panne de plateforme)
        # atteint l'état du cas (direct_check, cross_check) : interrompu et rejoué.
        outcome, compile_error = cross_check(language, case_dir, env, timeout_s,
                                             case["index"], outcome, compile_error)
    elapsed_ms = int((time.monotonic() - start) * 1000)
    if compile_error is not None:
        # Le préfixe est NOTRE texte (le message du compilateur ne vient qu'après) : le code
        # soumis ne peut pas le produire.
        review = needs_review(compile_error)
        outcome = CaseOutcome(False, compile_error, ran=False, skipped=review,
                              harness_build=is_harness_build_failure(compile_error),
                              cause="interrompu" if platform_aborted(compile_error)
                              else "revoir" if review else None)
    if EXIT_STATE.killed_by_signal and not outcome.passed:
        outcome.killed = True
    # Deux sources : EXIT_STATE.expired (run_proc, compilations) et outcome.timed_out, que les
    # runners posent eux-mêmes quand le COUPLE noteur/étudiant dépasse son temps limite
    # (run_pair n'arme pas EXIT_STATE) — sans la seconde, une exécution expirée des compilés
    # restait un 0.
    if (EXIT_STATE.expired or outcome.timed_out) and not outcome.passed:
        # Vaut aussi pour une COMPILATION expirée, que les runners rapportent en simple
        # « Échec de compilation » : c'est une cause NON CONCLUANTE, pas un sabotage.
        outcome.timed_out = True
        # Cas RÉEL : à revoir par l'enseignant, pas un 0 — rien ne distingue un code trop lent
        # d'un hôte chargé, et lui voit le code. Core met quand même 0 sur un quiz formatif
        # (sans relecture). Pas « interrompu » : la compilation ou l'exécution expirée vient du
        # code soumis, qui peut la provoquer — une relecture ne lui rend pas un essai. Les
        # canaris gardent leur traitement (canary_verdict).
        if not case.get("canary") and outcome.cause is None:
            outcome.cause = "revoir"
            outcome.detail = TIME_LIMIT_REVIEW + (" — " + outcome.detail if outcome.detail else "")
    if EXIT_STATE.grader_lost and not outcome.passed:
        # Saturation du tmpfs du NOTEUR (note_grader_fs_full) : panne de PLATEFORME, que le code
        # soumis ne peut pas provoquer — il n'y écrit pas. Cas INTERROMPU, sans note (job
        # « incomplet », tentative à reprendre), sauté pour canary_verdict ; et un détail
        # neutre : « le code écrit trop de fichiers » accusait l'étudiant. Avant la saturation
        # de /box : si les deux ont eu lieu, c'est la plateforme qui a manqué la première à
        # son rôle. Un cas interrompu n'a pas de note ; le job incomplet donne un 502
        # `sans_verdict`, que core compte jusqu'à son plafond (3) avant de garder la tentative
        # « à revoir ».
        outcome.skipped = True
        outcome.cause = "interrompu"
        outcome.detail = GRADER_FS_FULL_DETAIL
    elif EXIT_STATE.lost and not outcome.passed:
        # Saturation du tmpfs : NON IMPUTABLE, exactement comme une erreur interne. Sans ce
        # marquage, un canari tombé sur une saturation échouait, et canary_verdict concluait
        # « incoherents » → bandeau « falsification probable » et mise à zéro de TOUTE la
        # soumission, pour un disque plein. Ne pas accuser le noteur ni l'étudiant.
        #
        # SEULEMENT sur un cas en ÉCHEC : « perdue » est posé dès qu'une sortie de compilation
        # ou d'outil n'a pu être écrite, ou que la fermeture de `student.err` échoue, or le
        # verdict a pu conclure « réussi » — le nonce était alors bien sur `grader.err`. Un cas
        # vert n'a rien à protéger, et il recevait un détail qui le contredisait.
        outcome.skipped = True
        # Et DIRE la cause : le détail serait resté « Le harnais a renvoyé faux » (ou l'équivalent
        # du langage), envoyant l'étudiant chercher un bug de logique inexistant. Les deux
        # autres chemins de la même condition sont explicites, celui-ci doit l'être aussi.
        # `grader.err` au plafond (note_grader_output_lost) : c'est le HARNAIS qui a trop
        # écrit, pas le code soumis — le dire, sans changer le traitement.
        lost_detail = (GRADER_ERR_CAPPED_DETAIL if EXIT_STATE.grader_err_capped else
                       "Espace de travail saturé : le code écrit trop de fichiers ou trop "
                       "de sorties — notation impossible")
        # Cas déjà à revoir (temps limite) : garder son diagnostic, la saturation s'y ajoute.
        outcome.detail = (outcome.detail + " — " + lost_detail if outcome.cause == "revoir"
                          and outcome.detail else lost_detail)
        # Raison montrée à l'étudiant (case_reason) : l'espace de travail, pas un résultat faux —
        # sauf sur un cas déjà à revoir, qui reste « non corrigé ».
        outcome.workspace_lost = not EXIT_STATE.grader_err_capped and outcome.cause is None
        # `grader.err` au plafond sur un cas RÉEL : verdict PERDU par la faute du harnais (le
        # code soumis seul ne peut pas l'y pousser) — rien ne dit qu'il a rendu faux, donc pas de
        # 0 : à revoir (#116), « non corrigé » pour l'étudiant, détail pour l'enseignant.
        if EXIT_STATE.grader_err_capped and outcome.cause is None and not case.get("canary"):
            outcome.cause = "revoir"
    return outcome, elapsed_ms


# ────────────────────────── mode « exec » (ex-Piston) ──────────────────────────
# Exécution générique d'un programme assemblé par execution-service : les interprétés/SQL/vues
# (programmes RPC 2-processus à nonce, inchangés) et le bouton « Exécuter » de tous les langages.
# TOUT tourne sous l'UID étudiant, compilation comprise (le job entier est non fiable, comme dans
# Piston : le noteur assemblé embarque sa propre protection). Sémantique de sortie à la Piston :
# étapes {stdout, stderr, code, signal} — signal = "SIGKILL" en cas de temps dépassé.

EXEC_OUTPUT_CAP = 1_200_000     # ≥ 1 Mio : le dump SQL de la phase 1 peut approcher 512 Ki
EXEC_COMPILE_TIMEOUT_S = 60
EXEC_DEFAULT_TIMEOUT_S = 3


def exec_commands(runtime, entry):
    """(commande de compilation ou None, commande d'exécution) pour un runtime donné."""
    if runtime == "python":
        # -I (mode isolé) : le dossier du script n'entre PAS dans sys.path, pas plus que le
        # site utilisateur ($HOME est inscriptible) ni PYTHONPATH. Sans lui, sys.path[0] valait
        # /box/src, que le serveur étudiant peut écrire : un `import numpy` du harnais (ou tout
        # module pas encore chargé, y compris ceux que numpy importe à son tour) était résolu
        # d'abord dans ce dossier, et un fichier `pickle.py` déposé par le code soumis
        # s'exécutait DANS le noteur — où il lisait le nonce. Le noteur n'importe rien de son
        # dossier ; student_server.py est lancé à part (sys.executable), sans cette option.
        return None, ["python3", "-I", entry]
    if runtime == "javascript":
        # --disable-sigusr1 : un SIGUSR1 n'ouvre pas l'inspecteur (défense en profondeur : les
        # noteurs Node l'ignorent déjà). Sous le même UID, le code soumis pouvait l'envoyer au
        # noteur et lire le nonce par l'inspecteur.
        return None, ["node", "--disable-sigusr1", entry]
    if runtime == "typescript":
        # Transpile tous les .ts côte à côte (le grader spawn `node student_server` → .js résolu).
        # --noCheck : transpilation seule, typage permissif à l'exécution (parité avec l'ancien
        # runtime Piston ; les erreurs de SYNTAXE restent des erreurs de compilation).
        return (["sh", "-c", "tsc --noCheck --target es2020 --module commonjs --esModuleInterop "
                             "--skipLibCheck *.ts"],
                ["node", "--disable-sigusr1", entry[:-3] + ".js" if entry.endswith(".ts") else entry])
    if runtime == "php":
        return None, ["php", entry]
    if runtime == "bash":
        return None, ["bash", entry]
    if runtime == "sqlite3":
        # -bail : une erreur SQL arrête le script avec un exit non nul (verdict « erreur SQL »).
        # -safe : coupe .shell/.system/.read/.import/.output, ATTACH, readfile/writefile… Le
        # programme arrive par STDIN, ouvert par root sur un fichier root 0600 (cf.
        # exec_main) : il porte les sentinelles au nonce, et la table virtuelle fsdir, que
        # -safe laisse passer, lisait encore main.sql quand l'étudiant en était propriétaire.
        return None, ["sqlite3", "-safe", "-bail", "-batch", ":memory:"]
    if runtime == "c":
        return ["gcc", "-O2", entry, "-o", "prog", "-lm"], ["./prog"]
    if runtime == "c++":
        return ["g++", "-std=c++20", "-O2", entry, "-o", "prog"], ["./prog"]
    if runtime == "java":
        return None, ["java", entry]  # mode fichier-source (JEP 330)
    if runtime == "csharp":
        return ["mcs", entry, "-out:prog.exe"], ["mono", "prog.exe"]
    if runtime == "go":
        # Compilation SÉPARÉE (budget EXEC_COMPILE_TIMEOUT_S) : `go run` compilait dans la
        # fenêtre de run (défaut 3 s) — un « Exécuter » correct pouvait être « Interrompu ».
        return ["go", "build", "-o", "prog", entry], ["./prog"]
    if runtime == "rust":
        # Même édition que la notation : sans --edition, rustc compile en 2015, et un code
        # accepté à la notation pouvait échouer au bouton « Exécuter ».
        return ["rustc", "-O", "--edition", "2021", entry, "-o", "prog"], ["./prog"]
    return None, None


# Taille ECHAPPEE maximale d'une sortie : le double du plafond en caracteres, car un texte
# ordinaire s'echappe au plus en double (saut de ligne, guillemet, barre oblique inverse) et doit
# passer INTACT — un dump SQL de la phase 1 en depend. Seuls les caracteres de controle
# (6 octets chacun) peuvent depasser.
EXEC_JSON_CAP = 2 * EXEC_OUTPUT_CAP + 1024


def bound_json(src_text, ceiling=EXEC_JSON_CAP):
    """Borne la taille ECHAPPEE d'une sortie, telle qu'elle partira dans le JSON. PURE (testee).

    read_capped borne les CARACTERES ; mais un caractere de controle s'echappe en six octets
    (\\u0001) : une sortie qui en est pleine faisait six fois le plafond, deux sorties par
    etape, et execution-service (256 Mo de tas en prod) relisait le tout en memoire. Au-dela du
    plafond, on garde la TETE et la QUEUE, comme read_capped : la queue porte les verdicts."""
    if len(json.dumps(src_text, ensure_ascii=False)) <= ceiling:
        return src_text
    keep_chars = max(ceiling // 12 - 64, 0)   # pire cas : 6 octets par caractere, tete + queue
    return (src_text[:keep_chars]
            + "\n… " + TRUNCATION_MARKER + " : trop de caractères de contrôle)\n"
            + (src_text[-keep_chars:] if keep_chars else ""))


def exec_stage(code, timed_out, out_path, err_path):
    # Processus tué par un signal (OOM du cgroup, limite mémoire…) : returncode négatif →
    # rapporté comme SIGNAL, à la Piston (code null + signal), comme un temps dépassé.
    signal_name = None
    if timed_out:
        signal_name = "SIGKILL"
    elif code is not None and code < 0:
        try:
            signal_name = signal.Signals(-code).name
        except ValueError:
            signal_name = "SIG" + str(-code)
        code = None
    # `temps_depasse` : posé par le superviseur SEUL, qui a tué l'étape au temps limite. Le
    # signal n'y suffit pas : en mode exec, le code soumis partage l'UID du noteur et peut le
    # tuer lui-même par un SIGKILL — lu comme un temps dépassé, son 0 devenait une relecture
    # (#116, ExecutionService.noteTimeLimit).
    return {"stdout": bound_json(read_capped(out_path, EXEC_OUTPUT_CAP)),
            "stderr": bound_json(read_capped(err_path, EXEC_OUTPUT_CAP)),
            "code": code, "signal": signal_name, "temps_depasse": bool(timed_out)}


def exec_env(work):
    env = dict(base_env(BOX))
    env["HOME"] = os.path.join(work, "home")
    env["TMPDIR"] = os.path.join(work, "tmp")
    env["GOCACHE"] = os.path.join(work, "gocache")
    env["GOPATH"] = os.path.join(work, "gopath")
    env["CARGO_TARGET_DIR"] = os.path.join(work, "target")
    return env


def exec_output_dir():
    """Dossier des sorties capturées du mode exec : à root, hors de tout dossier étudiant."""
    return os.path.join(BOX, ".sorties")


def exec_main(job):
    src = os.path.join(BOX, "src")
    work = os.path.join(BOX, "work")
    for name in ("home", "tmp"):
        os.makedirs(os.path.join(work, name), exist_ok=True)
    # Tout le job est non fiable : sources possédées par l'étudiant (le grader s'auto-supprime).
    for root, dirs, files in walk_tree(BOX):
        for name in dirs + files:
            os.chown(os.path.join(root, name), STUDENT_UID, STUDENT_GID)
    # /box lui-même reste à ROOT (0755), et les sorties capturées vivent dans un dossier root
    # 0700 : root les relit PAR LEUR CHEMIN (exec_stage). Posées dans /box/work, qui appartient à
    # l'étudiant, le code exécuté pouvait effacer run.err pendant son exécution et en créer un à
    # lui à la place — root écrivait dans l'ancien inode et relisait le nouveau, donc une sortie
    # choisie par le code noté (un nonce lu ailleurs suffisait alors à passer).
    os.chown(BOX, 0, 0)
    os.chmod(BOX, 0o755)
    outputs = exec_output_dir()
    os.makedirs(outputs, exist_ok=True)
    os.chown(outputs, 0, 0)
    os.chmod(outputs, 0o700)

    runtime = job.get("runtime", "")
    entry = job.get("entry", "")
    compile_cmd, run_cmd = exec_commands(runtime, entry)
    if run_cmd is None:
        print(json.dumps({"v": 1, "error": "runtime non pris en charge : " + runtime}))
        return
    if not student_filter_available():
        print(json.dumps({"v": 1, "error": STUDENT_FILTER_UNAVAILABLE}))
        return
    announce_submitted_code_stage()
    env = exec_env(work)

    stdin_path = None
    if runtime == "sqlite3":
        # Le programme SQL porte les sentinelles au nonce : il doit rester ILLISIBLE pour le
        # code soumis, qui tourne dans le même processus sqlite3 (sous l'UID étudiant). Root
        # le verrouille en 0600 AVANT tout lancement, puis l'ouvre lui-même comme stdin
        # (run_proc) : le processus reçoit le descripteur sans pouvoir rouvrir le fichier.
        # Le stdin éventuel du job est ignoré : pour SQL, stdin EST le programme.
        stdin_path = os.path.join(src, entry)
        set_owner_mode(stdin_path, 0, 0, 0o600)
    elif job.get("stdin"):
        stdin_path = os.path.join(BOX, "stdin.txt")
        with open(stdin_path, "w", encoding="utf-8") as f:
            f.write(job["stdin"])
        os.chown(stdin_path, STUDENT_UID, STUDENT_GID)

    compile_stage = None
    if compile_cmd is not None:
        # Même preexec que la compilation du code soumis en notation : UID étudiant, SANS les
        # rlimits du run. RLIMIT_NPROC (128, threads compris) s'appliquait à `go build`, qui
        # lance un fil par cœur et par paquet : sur un hôte à beaucoup de cœurs, un code correct
        # pouvait échouer en EAGAIN à la compilation.
        code, timed_out = run_proc(compile_cmd, src, env, EXEC_COMPILE_TIMEOUT_S,
                                   os.path.join(outputs, "cc.out"), os.path.join(outputs, "cc.err"),
                                   preexec_student_compile)
        compile_stage = exec_stage(code, timed_out, os.path.join(outputs, "cc.out"),
                                   os.path.join(outputs, "cc.err"))
        if timed_out or code != 0:
            print(json.dumps({"v": 1, "compile": compile_stage, "run": None}, ensure_ascii=False))
            return

    timeout_s = max(1, min(MAX_RUN_TIMEOUT_S,
                           int(job.get("timeout_ms") or EXEC_DEFAULT_TIMEOUT_S * 1000) // 1000))
    if runtime == "java":
        # Mode fichier-source (JEP 330) : la COMPILATION vit dans la fenêtre de run, et la JVM
        # froide y ajoute 1 à 2 s — avec le défaut de 3 s, un « Exécuter » correct pouvait être
        # « Interrompu » par intermittence. Plancher dédié.
        timeout_s = max(timeout_s, VM_FLOOR_S)
    code, timed_out = run_proc(run_cmd, src, env, timeout_s,
                               os.path.join(outputs, "run.out"), os.path.join(outputs, "run.err"),
                               demote_student, stdin_path=stdin_path)
    run_stage = exec_stage(code, timed_out, os.path.join(outputs, "run.out"),
                           os.path.join(outputs, "run.err"))
    print(json.dumps({"v": 1, "compile": compile_stage, "run": run_stage}, ensure_ascii=False))


STAGING = "/opt/moodit/staging"


def wait_for_files():
    """Le job est copié par docker cp AVANT le démarrage dans STAGING (couche image : docker cp
    ne sait pas écrire dans un tmpfs). On attend la sentinelle .ready (dernière entrée du tar)
    puis on DÉPLACE le job dans le tmpfs /box — seul point d'écriture du code étudiant."""
    deadline = time.monotonic() + READY_WAIT_S
    ready = os.path.join(STAGING, ".ready")
    while not os.path.exists(ready):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    os.makedirs(BOX, exist_ok=True)
    for name in os.listdir(STAGING):
        if name != ".ready":
            shutil.move(os.path.join(STAGING, name), os.path.join(BOX, name))
    remove_tree(STAGING)
    return True


def after_case_cleanup(language, case):
    """Isolation inter-cas : un processus étudiant qui a fait fork + setsid a quitté le groupe tué
    au timeout — il survivrait au cas et pourrait peser sur (voire tracer, même UID) les cas
    suivants. Balayage de TOUT processus UID étudiant, puis /tmp, /dev/shm et /dev/mqueue vidés."""
    kill_student_survivors()
    purge_shared_dirs()
    if language == "go":
        # GOPATH étudiant vidé à chaque cas (aucune dépendance : il ne sert à rien d'un cas
        # à l'autre). Le GOCACHE est gardé : le vider recompilerait la bibliothèque standard
        # à chaque cas. Le code soumis peut y écrire, mais n'y nuit qu'à SA propre note (cas
        # suivants sautés, cause « espace ») : il ne peut pas y forger de verdict.
        reset_go_student_dirs(keep_cache=True)
    # Le tmpfs /box est compté dans la MÉMOIRE du conteneur : les artefacts de build du cas
    # (target cargo ~50-100 Mo, HOME/TMP de compilation) ne servent plus après son verdict —
    # les accumuler faisait saturer une question Rust à beaucoup de cas (ENOSPC déguisé en
    # « Échec de compilation », voire OOM). Le gocache partagé, lui, sert aux cas suivants.
    # Le cas est noté : TOUT son répertoire est libéré, work/ compris (HOME et TMPDIR de
    # l'étudiant — ses seuls points d'écriture). Ne libérer que les caches de build laissait
    # un code qui écrit des fichiers saturer le tmpfs /box, partagé par tous les cas : les
    # suivants ne compilaient plus, canaris inclus, et la soumission — honnête mais boguée —
    # était étiquetée « falsification probable ». Seule exception : le GOCACHE étudiant (Go
    # seulement, hors cases/), gardé d'un cas à l'autre (voir reset_go_student_dirs).
    remove_tree(case_dir_of(case["index"]))
    # Le dossier privé du noteur (son tmpfs, cf. GRADER_PRIVATE) part aussi : binaire, sources,
    # sorties. Seul le cache Go du noteur, hors des dossiers de cas, sert aux cas suivants.
    remove_tree(grader_private_path(case_dir_of(case["index"])))


def main():
    # AVANT tout chown/setuid : l'UID étudiant de ce conteneur est tiré au sort.
    randomize_student_uid()
    if not wait_for_files():
        print(json.dumps({"v": 1, "error": "fichiers du job non reçus"}))
        return
    with open(os.path.join(BOX, "job.json"), "r", encoding="utf-8") as f:
        job = json.load(f)
    # job.json decrit TOUS les cas (caches et canaris compris ; le code des harnais, lui, est dans
    # l'arbre des cas) : il est DEPLACE ici par
    # wait_for_files avec les perms du tar, donc potentiellement lisible. En mode NOTATION, on le
    # ferme MAINTENANT, root l'ayant deja lu (l'arbre des cas est verrouille plus loin, avant le
    # premier cas). Le mode exec rend ensuite tout /box a l'etudiant (exec_main), job.json
    # compris : sans danger, ce job ne porte aucun secret.
    try:
        os.chown(os.path.join(BOX, "job.json"), 0, 0)
        os.chmod(os.path.join(BOX, "job.json"), 0o600)
    except OSError:
        pass
    if job.get("mode") == "exec":
        exec_main(job)
        return
    # Mode NOTATION seulement (le mode exec donne /box a l'etudiant, et root n'y repasse pas).
    # /box est un tmpfs monte en 1777 : l'etudiant pouvait y poser `/box/cargo -> /`, et root le
    # suivait au cas suivant. Rien n'y a besoin d'ecrire a la racine hors root (les dossiers
    # etudiants sont crees puis donnes par root) : 0755.
    os.chown(BOX, 0, 0)
    os.chmod(BOX, 0o755)
    language = job["language"]
    global START_CODE
    START_CODE = job.get("start_code") or ""
    if language not in RUNNERS:
        print(json.dumps({"v": 1, "error": "langage non pris en charge : " + language}))
        return
    if not student_filter_available():
        print(json.dumps({"v": 1, "error": STUDENT_FILTER_UNAVAILABLE}))
        return
    # tmpfs du noteur fermé à l'UID étudiant avant tout cas (cf. GRADER_PRIVATE).
    grader_fs_ready()
    if language == "go":
        # Dossiers de build ETUDIANTS, Go seulement : le compilateur du code soumis tourne sous
        # son UID. Créés pour tous les langages, ils étaient un point d'écriture de l'étudiant
        # jamais vidé, hors de cases/.
        reset_go_student_dirs()
    timeout_s = max(1, min(MAX_RUN_TIMEOUT_S,
                           int(job.get("timeout_ms") or DEFAULT_RUN_TIMEOUT_S * 1000) // 1000))
    if language in ("java", "csharp"):
        # Plancher VM (en mode exec, appliqué à Java seulement) : la JVM (ou mono)
        # mettent couramment 2 à 5 s à démarrer — un temps limite court mais légitime du prof
        # (1-5 s) tuait sinon TOUS les cas, canaris compris → « falsification probable » à tort.
        timeout_s = max(timeout_s, VM_FLOOR_S)

    cases = job["cases"]
    # Canaris et NONCES : valeurs tirées MAINTENANT (imprévisibles), ordre d'exécution mélangé.
    # Le nonce ne va JAMAIS dans une source : il est passé au générateur du noteur, qui le
    # compile dans SON programme — celui où aucun code soumis ne tourne. Un code soumis ne peut
    # donc pas le lire, et ne peut pas produire la seule chose qui vaut réussite.
    rng = random.SystemRandom()
    # Noms de dossiers IMPRÉVISIBLES avant tout le reste (cf. CASE_DIRS).
    hide_case_dirs(cases)
    for case in cases:
        case_dir = case_dir_of(case["index"])
        TOKENS[case["index"]] = str(rng.randrange(10**12, 10**13))
        subst = {}
        if case.get("canary") == "pass":
            a = rng.randrange(100000, 999999)
            subst.update({"__MOODIT_A__": str(a), "__MOODIT_B__": str(a)})
        elif case.get("canary") == "fail":
            a = rng.randrange(100000, 999999)
            subst.update({"__MOODIT_A__": str(a),
                          "__MOODIT_B__": str(a + 1 + rng.randrange(1000))})
        substitute_placeholders(case_dir, subst)
    # Verrou de TOUS les src/ AVANT le premier cas : chaque cas ne verrouillait que le sien a
    # son tour, donc un cas en cours pouvait lire le harnais des AUTRES cas — cas caches
    # compris. root lit toujours a travers (il construit chaque noteur), le processus etudiant
    # recoit EACCES. Le verrou par cas reste, en defense en profondeur.
    for case in cases:
        lock_src_dir(case_dir_of(case["index"]))
    order = list(cases)
    rng.shuffle(order)

    outcomes = {}
    timings = {}
    # Budget GLOBAL du job (ms), transmis par execution-service : son mur de conteneur moins
    # une marge. Au-delà, le superviseur CLÔT proprement et renvoie les verdicts obtenus — les
    # cas non exécutés comptent échoués avec un détail explicite. Sans lui, le démon tuait le
    # conteneur au mur et TOUT le travail était perdu : 502 → la tentative de l'étudiant était
    # supprimée (sans rejouage), de façon reproductible sur une question à beaucoup de cas.
    budget_ms = job.get("budget_ms")
    deadline = (time.monotonic() + budget_ms / 1000.0) if budget_ms else None
    # Les CANARIS gardent leur part du budget : sans réserve, un code dont chaque cas coûte
    # cher pouvait faire sauter la fin de la file — canaris compris — et neutraliser ainsi le
    # contrôle anti-falsification (le cas sauté ne pouvant, à juste titre, accuser personne).
    # Un dépassement saute donc des cas RÉELS en premier. L'ordre reste tiré au sort : exécuter
    # les canaris d'abord les rendrait reconnaissables.
    canary_reserve_s = 0.0
    if deadline is not None and budget_ms:
        canary_reserve_s = canary_reserve_seconds(budget_ms / 1000.0, timeout_s)
    total_canaries = sum(1 for c in cases if c.get("canary"))
    pending_canaries = total_canaries

    # Ligne témoin JUSTE AVANT la boucle des cas, la première étape qui exécute du code soumis
    # (sa compilation, puis le programme). Tout ce qui précède est la mise en place de la
    # plateforme — recopie des dossiers de cas (hide_case_dirs lève exprès une OSError si un
    # original reste en place), gabarits des canaris, verrou des src/, dossiers Go — et ne lance
    # rien de soumis : un échec y est une panne de plateforme, non comptée contre l'étudiant.
    # Annoncée avant, cette panne devenait « sans verdict », comptée contre lui.
    announce_submitted_code_stage()
    for case in order:
        if case.get("canary"):
            pending_canaries -= 1   # à partir d'ici, ce canari ne réclame plus sa part
        if box_exhausted():
            # Espace de travail saturé par un cas précédent (ce qui survit d'un cas à l'autre :
            # l'artefact gardé et, en Go, le cache de compilation de l'étudiant). Cause « espace »,
            # IMPUTABLE : le cas est noté en échec. Jamais une accusation de falsification : un
            # cas « sauté » n'entre pas dans le verdict des canaris.
            outcomes[case["index"]] = CaseOutcome(
                False, "Espace de travail saturé : le code écrit trop de fichiers (ou des "
                       "fichiers trop gros) dans l'espace de travail (cache de compilation "
                       "compris).",
                ran=False, skipped=True, cause="espace")
            timings[case["index"]] = 0
            event("espace_sature", case=case["index"])
            continue
        # Un cas réel doit laisser intacte la réserve des canaris PAS ENCORE exécutés ; un
        # canari puise dedans.
        case_deadline = deadline
        if deadline is not None and not case.get("canary"):
            case_deadline = deadline - pending_canary_reserve(
                canary_reserve_s, total_canaries, pending_canaries)
        if case_deadline is not None and time.monotonic() >= case_deadline:
            outcomes[case["index"]] = CaseOutcome(
                False, "Non exécuté : budget de notation dépassé (trop de cas ou cas trop longs)",
                ran=False, skipped=True, cause="budget")
            timings[case["index"]] = 0
            event("budget_depasse", case=case["index"])
            continue
        try:
            outcome, ms = execute_case(language, case, timeout_s)
        except Exception as e:  # défaut du superviseur : fail-closed, jamais de faux « réussi »
            log("superviseur: exception sur le cas %s : %r" % (case["index"], e))
            # skipped=True : NON IMPUTABLE. Le cas échoue (fail-closed), mais un canari tombé
            # sur une erreur interne — un /box saturé, par exemple — passait sinon par la porte
            # « incoherents » de canary_verdict, donc par « falsification probable » et la mise
            # à zéro de toute la soumission. Une défaillance du noteur ne doit jamais accuser.
            # Seule une exception de LOGIQUE est « non imputable » (-> 502, tentative a
            # reprendre). Une OSError vient de l'ENVIRONNEMENT — disque, liens, processus — que
            # l'etudiant partage et peut provoquer : en faire un 502 lui offrait un reessai a
            # volonte. Elle reste skipped (aucune accusation de falsification), mais elle note.
            # Une saturation du tmpfs du NOTEUR, que le code soumis n'atteint pas, est une
            # panne de plateforme : cas interrompu, non noté (cf. note_grader_fs_full).
            cause = exception_cause(e)
            outcome, ms = CaseOutcome(
                False,
                {"environnement": "Notation impossible : espace de travail épuisé ou modifié "
                                  "par le code soumis",
                 "interrompu": GRADER_FS_FULL_DETAIL}.get(cause, "Erreur interne du noteur"),
                ran=False, skipped=True, cause=cause), 0
            event("noteur_sature" if cause == "interrompu" else "erreur_superviseur",
                  case=case["index"], detail=repr(e))
        outcomes[case["index"]] = outcome
        timings[case["index"]] = ms
        # Nettoyage d'après-cas (after_case_cleanup) protégé : une exception ici, hors du try du cas, tuait le
        # superviseur sans JSON (502 « sans verdict », réessai offert au code soumis).
        try:
            after_case_cleanup(language, case)
        except Exception as e:
            log("superviseur: nettoyage après le cas %s : %r" % (case["index"], e))
            event("erreur_superviseur", case=case["index"], detail=repr(e))

    # Verdict des canaris : significatif seulement si leurs runs ont eu lieu (sinon l'échec de
    # compilation du code étudiant les explique déjà, et les vrais cas échouent de toute façon).
    canaries = canary_verdict(cases, outcomes)

    results = []
    for case in cases:
        if case.get("canary"):
            continue
        outcome = outcomes[case["index"]]
        passed, detail = outcome.passed, outcome.detail
        if canaries == "incoherents":
            passed = False
            detail = ("⚠ Incohérence détectée pendant la notation (falsification probable). "
                      + (detail or ""))
        reason, reason_detail = case_reason(outcome, canaries)
        results.append({"index": case["index"], "name": case.get("name", ""),
                        "passed": bool(passed),
                        "detail": redact_tokens(detail),
                        # Raison sûre, montrée à l'étudiant (cf. case_reason).
                        "raison": reason,
                        "raison_detail": redact_tokens(reason_detail) if reason_detail else None,
                        # Cas dont le harnais n'a pas pu tourner (#116) : à l'enseignant.
                        "a_revoir": outcome.cause == "revoir" and canaries != "incoherents",
                        "ms": timings[case["index"]]})

    # Un verdict de FALSIFICATION l'emporte : des canaris incoherents ne doivent jamais devenir
    # une tentative a reprendre, meme si un cas a aussi subi une erreur interne.
    incomplete = job_incomplete(
        canaries, (outcomes[c["index"]] for c in cases if not c.get("canary")))
    review = job_review(canaries, (outcomes[c["index"]] for c in cases if not c.get("canary")))
    print(json.dumps({"v": 1, "results": results, "events": EVENTS, "canaries": canaries,
                      "incomplet": incomplete, "a_revoir": review},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()

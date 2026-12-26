package com.moodit.execution_service.sandbox;

import com.github.dockerjava.api.DockerClient;
import com.github.dockerjava.api.async.ResultCallback;
import com.github.dockerjava.api.command.CreateContainerResponse;
import com.github.dockerjava.api.command.InspectContainerResponse;
import com.github.dockerjava.api.command.WaitContainerResultCallback;
import com.github.dockerjava.api.exception.DockerClientException;
import com.github.dockerjava.api.exception.NotFoundException;
import com.github.dockerjava.api.model.Capability;
import com.github.dockerjava.api.model.Frame;
import com.github.dockerjava.api.model.HostConfig;
import com.github.dockerjava.api.model.LogConfig;
import com.github.dockerjava.api.model.StreamType;
import com.github.dockerjava.api.model.Ulimit;
import com.github.dockerjava.core.DefaultDockerClientConfig;
import com.github.dockerjava.core.DockerClientImpl;
import com.github.dockerjava.zerodep.ZerodepDockerHttpClient;
import org.apache.commons.compress.archivers.tar.TarArchiveEntry;
import org.apache.commons.compress.archivers.tar.TarArchiveOutputStream;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * Lance le CONTENEUR RUNNER jetable d'une exécution (#116) — notation compilée comme mode exec
 * des interprétés, SQL et vues ({@link RunnerExec}) — et en rapporte la sortie JSON du
 * superviseur. Un conteneur par évaluation : réseau coupé, écritures étudiantes confinées aux
 * trois tmpfs bornés {@code /box}, {@code /tmp} et {@code /dev/shm} (plus les files POSIX de
 * {@code /dev/mqueue}, bornées par RLIMIT_MSGQUEUE et vidées entre deux cas) — un quatrième tmpfs,
 * {@code /opt/moodit/prive/noteur}, porte les fichiers du noteur des compilés et reste fermé à
 * l'UID étudiant, qui n'en traverse pas le parent ({@link #GRADER_FS}) —, mémoire/PID/CPU bornés,
 * toutes les capacités retirées sauf le minimum du superviseur, {@code no-new-privileges}.
 * {@code SYS_PTRACE} n'est PLUS accordée : elle servait à tracer le code soumis pour détecter une
 * lecture du harnais, ce qui n'a plus d'objet depuis que le harnais n'entre dans aucun fichier ni
 * processus qu'il puisse atteindre (#116). Les fichiers du job sont copiés AVANT le démarrage dans la zone de transit de l'image
 * ({@code /opt/moodit/staging}, 0600 root — {@code docker cp} ne sait pas écrire dans un
 * tmpfs), puis déplacés dans le tmpfs {@code /box} par le superviseur (pas de montage hôte :
 * compatible docker-outside-of-docker) ; le conteneur est détruit à la fin, succès ou non.
 *
 * Une erreur d'infrastructure (démon Docker injoignable, image absente) devient une
 * {@link SandboxException} → 502 de cause « indisponible » : côté core, la tentative en attente
 * est SUPPRIMÉE (quiz:attempt-failed) et l'étudiant resoumet, sauf relance de l'enseignant, ou
 * plafond d'échecs atteint sur un quiz sans reprise (gardée « à revoir », cf. QuizService#failGrading) — pas de rejouage automatique, d'où
 * l'attente interne généreuse (EXEC_INTERNAL_QUEUE_WAIT_MS). Un conteneur qui a TOURNÉ sans
 * rendre de verdict (mur atteint, superviseur muet) lève une {@link NoVerdictException} → 502 de
 * cause « sans_verdict », comptée par core : au plafond, la tentative reste « à revoir ».
 */
public class DockerSandbox {

    private static final Logger log = LoggerFactory.getLogger(DockerSandbox.class);

    /**
     * Sortie (stdout = JSON du superviseur), code de sortie du conteneur, et {@code oomKilled} :
     * l'état {@code State.OOMKilled} de Docker, lu avant la suppression. Il vaut vrai dès qu'UN
     * processus du conteneur a été tué par l'OOM (mesuré : même quand le superviseur a rendu son
     * JSON et que la sortie vaut 0), donc ne dit rien seul.
     */
    public record ContainerRun(byte[] stdoutBytes, String stderr, long exitCode, boolean oomKilled) {

        /**
         * stdout gardé en OCTETS : c'est le JSON du superviseur, que Jackson lit directement
         * ({@code readTree(byte[])}) — sans la chaîne UTF-16 intermédiaire qui doublait le pic
         * mémoire d'un gros JSON (cf. {@link DockerSandbox#LOG_CAP_BYTES}).
         */
        public ContainerRun {
            stdoutBytes = stdoutBytes == null ? new byte[0] : stdoutBytes;
        }

        public ContainerRun(String stdout, String stderr, long exitCode, boolean oomKilled) {
            this(stdout == null ? null : stdout.getBytes(StandardCharsets.UTF_8), stderr,
                    exitCode, oomKilled);
        }

        public ContainerRun(String stdout, String stderr, long exitCode) {
            this(stdout, stderr, exitCode, false);
        }

        /** stdout décodé (UNE fois, sur tous les octets) : diagnostics et tests seulement. */
        public String stdout() {
            return new String(stdoutBytes, StandardCharsets.UTF_8);
        }

        /**
         * Le SUPERVISEUR lui-même a-t-il été tué par l'OOM ? Sortie 137 (SIGKILL du PID 1) ET
         * OOMKilled : à n'interpréter qu'en l'absence de verdict. Le superviseur est à
         * oom_score_adj -1000 et le code soumis ne peut plus abaisser le sien
         * ({@link DockerSandbox#SUPERVISOR_OOM_SCORE_ADJ}) : ce cas signale une isolation
         * rompue, à corriger — jamais une faute de l'étudiant.
         */
        public boolean supervisorOomKilled() {
            return oomKilled && exitCode == 137;
        }
    }

    /** Étiquette posée sur tout conteneur runner : permet de retrouver les orphelins. */
    public static final String RUNNER_LABEL = "moodit.runner";

    /**
     * Établissement de la connexion au démon : au-delà, il est tenu pour injoignable. MIROIR
     * côté core : {@code ExecutionClient.CONTAINER_LIFECYCLE_MS} et
     * {@code DAEMON_CALLS_OUTSIDE_WALL} (7 appels hors mur : info, create, copie, start,
     * exitCodeIfStopped, oomKilled, suppression du finally) — changer cette borne, ou ajouter un
     * appel au démon dans {@link #run}, impose de revoir ce miroir.
     */
    static final Duration CONNECTION_TIMEOUT = Duration.ofSeconds(5);

    /**
     * Silence maximal du démon pendant une réponse (info, create, copie, start, suppression,
     * liste, inspection, ping). Sans cette borne, un démon qui accepte la connexion sans répondre bloquait
     * le fil indéfiniment, avec sa place du sémaphore du sandbox : trois appels suffisaient à rendre
     * l'exécution indisponible jusqu'au redémarrage du service. Ne s'applique PAS à {@code /wait},
     * silencieux jusqu'à la fin du conteneur (voir {@link #waitClient()}). MIROIR côté core
     * ({@code ExecutionClient.CONTAINER_LIFECYCLE_MS}, {@code DAEMON_CALLS_OUTSIDE_WALL}) :
     * cf. {@link #CONNECTION_TIMEOUT}.
     */
    static final Duration RESPONSE_TIMEOUT = Duration.ofSeconds(60);

    /**
     * Réglages IPC du conteneur (espace de noms IPC privé, donc sans effet sur l'hôte).
     *
     * <p>Un segment de mémoire partagée System V ({@code shmget}) jamais détruit SURVIT à son
     * créateur : compté dans le cgroup, il n'est ni borné par la taille de {@code /dev/shm}, ni
     * vidé entre deux cas, ni rendu quand le superviseur tue le code soumis. L'OOM du cgroup
     * finissait donc par tuer le superviseur lui-même (PID 1) : conteneur mort sans JSON, 502,
     * tentative supprimée et rejouable à volonté sur une question à tentative unique.
     * {@code shm_rmid_forced=1} fait détruire un segment dès que plus aucun processus n'y est
     * attaché — tuer le code soumis rend alors sa mémoire, et le verdict reste imputable.
     *
     * <p>Les files de messages System V ont le même défaut (elles survivent, et leur contenu est
     * compté dans le cgroup) sans réglage équivalent : {@code msgmni=0} interdit d'en créer.
     * Aucune des chaînes de compilation ni aucun des interpréteurs des runners ne s'en sert.
     *
     * <p>Les SÉMAPHORES System V aussi : un jeu de 32 000 sémaphores coûte environ 2 Mio comptés
     * dans le cgroup, survit à son créateur et n'est borné par aucun rlimit — 250 jeux suffisaient
     * à refaire tuer le superviseur (mesuré : sortie 137 en 1,6 s sous 512 Mo). Le dernier champ de
     * {@code kernel.sem} (semmni, nombre de jeux) à 0 interdit d'en créer ; les trois premiers
     * (semmsl, semmns, semopm) sont au minimum.
     */
    static final Map<String, String> IPC_SYSCTLS = Map.of(
            "kernel.shm_rmid_forced", "1",
            "kernel.msgmni", "0",
            "kernel.sem", "1 1 1 0");

    /**
     * Nombre maximal de fichiers et dossiers (inodes) de chaque tmpfs du conteneur.
     *
     * <p>La taille d'un tmpfs ne borne que le CONTENU des fichiers. Par défaut le noyau y autorise
     * un inode par deux pages de mémoire de l'hôte (deux millions sur 16 Go), et chaque fichier
     * VIDE à nom long coûte environ 1,2 Ko de mémoire noyau comptée dans le cgroup : 320 000
     * fichiers vides suffisaient à faire tuer le superviseur par l'OOM (sortie 137 en 3 s sous
     * 512 Mo, en 24 s sous 1,5 Go) — conteneur mort sans JSON, 502, tentative rejouable.
     *
     * <p>Plafonds LARGES devant le besoin réel, mesuré sur des jobs de 1 et 6 cas : au plus 1 821
     * inodes sur {@code /box} (Go, dont le cache de compilation domine ; moins de 70 pour Java,
     * Rust, C#, C et C++), 3 sur {@code /tmp}, 2 sur {@code /dev/shm}. Au plafond, les trois
     * tmpfs coûtent ensemble une cinquantaine de Mo de mémoire noyau, quelle que soit la mémoire
     * du conteneur ; celui du noteur ({@link #GRADER_INODES}), que seuls root et le noteur
     * remplissent, en ajoute au plus cinq.
     *
     * <p>MIROIR : deux constantes de supervisor.py sont dimensionnées sur ce plafond —
     * {@code BOX_MIN_FREE_INODES} (seuil d'inodes libres sous lequel /box est saturé) et
     * {@code STUDENT_ARTIFACT_MAX_FILES} (fichiers d'un artefact gardé tout le job). Les abaisser
     * de concert ; DockerEvaluatorTest.java_mirrors_match_the_supervisor_constants vérifie qu'elles
     * en restent une petite part.
     */
    static final int BOX_INODES = 32_768;
    static final int TMP_INODES = 4_096;
    static final int SHM_INODES = 1_024;
    /**
     * Inodes du tmpfs du noteur ({@link #GRADER_FS}). Seuls root et le noteur y écrivent (jamais
     * l'UID étudiant) : sources, binaire et sorties de compilation du noteur d'un cas, retirés
     * après lui, et le cache Go du noteur, gardé tout le job (bibliothèque standard : environ
     * 1 060 inodes à cache froid, cf. README des runners).
     */
    static final int GRADER_INODES = 4_096;

    /**
     * Point de montage du tmpfs du NOTEUR des compilés (miroir de {@code GRADER_PRIVATE} dans
     * supervisor.py). Ses fichiers dépendent du harnais ; posés dans {@code /box}, même dans un
     * dossier fermé, ils prenaient des numéros au compteur d'inodes de {@code /box}, propre à ce
     * système de fichiers, et décalaient ceux des fichiers du code soumis créés ensuite : un
     * code soumis qui compare les inodes des entrées de son cwd reconnaissait un canari dès son
     * démarrage. Un tmpfs distinct a son propre compteur. Monté {@code mode=0700} (root), puis
     * root:&lt;gid du noteur&gt; en 0710 par le superviseur.
     *
     * <p>Monté SOUS un parent, {@code /opt/moodit/prive}, que les images livrent en root 0700 et
     * que le superviseur passe en root:&lt;gid du noteur&gt; 0710 (le gid du noteur est tiré au
     * sort par conteneur) : l'UID étudiant ne le traverse pas. Monté à la racine
     * ({@code /noteur}), le tmpfs restait sondable malgré sa racine en 0710 — stat(2) et
     * statfs(2) n'exigent que la traversée des parents, et {@code statfs("/noteur")} donnait au
     * code soumis l'occupation du noteur. Mesuré dans les images : sous ce parent, statvfs et
     * stat du tmpfs rendent EACCES à un autre UID
     * (RunnerSandboxIntegrationTest.grader_fs_cannot_be_probed_by_the_submitted_code, côté
     * étudiant), et le noteur y travaille : il y est compilé et y ouvre sa source
     * (RpcGradingIntegrationTest.grader_inclusion_at_compile_time_refused, volet 1, côté
     * noteur).
     * {@code exec} : le binaire du noteur s'y exécute. Non compté parmi les points d'écriture de
     * l'UID étudiant, mais compté dans la mémoire du conteneur comme les trois autres.
     */
    static final String GRADER_FS = "/opt/moodit/prive/noteur";

    /**
     * {@code oom_score_adj} du conteneur, donc du superviseur (PID 1) : -1000, « jamais tué par
     * l'OOM ».
     *
     * <p>Si l'OOM du cgroup tue le PID 1, le conteneur meurt sans JSON : 502, tentative supprimée
     * et rejouable à volonté sur une question à tentative unique. Le superviseur remonte chaque
     * processus qu'il lance, irréversiblement — 1000 pour le code soumis, 500 pour le noteur des
     * compilés et les compilations root (cf. {@code mark_oom_victim} dans supervisor.py et la
     * capacité SYS_RESOURCE plus bas) : ce sont eux que l'OOM tue d'abord.
     * Mais une victime qui ne rend pas sa mémoire assez vite (tables de pages d'un processus
     * soumis, que le moissonneur de l'OOM ne libère pas) laisse l'OOM passer à la suivante : à
     * -500, le superviseur y passait encore (2 courses sur 6, sortie 137, sonde mmap sous
     * 512 Mo) ; à -1000, aucune sur 12 — l'allocation attend que la victime ait fini de mourir.
     *
     * <p>Contrepartie : une mémoire qui ne serait JAMAIS rendue (objet qui survit à son créateur)
     * bloquerait l'OOM au lieu de tuer le conteneur, jusqu'au mur. Ces objets sont bornés
     * ailleurs (tmpfs en taille et en inodes, IPC System V fermée, files POSIX de /dev/mqueue
     * bornées par RLIMIT_MSGQUEUE — {@link #MSGQUEUE_BYTES}, fixé ici dans le HostConfig — et
     * vidées entre deux cas) : ensemble, ils tiennent sous la mémoire du conteneur, ce que
     * vérifie {@code RunnerSandboxIntegrationTest}.
     */
    static final int SUPERVISOR_OOM_SCORE_ADJ = -1000;

    /**
     * RLIMIT_MSGQUEUE du conteneur (octets de files de messages POSIX par UID réel, soft = hard) :
     * la valeur par défaut du noyau, 800 Kio, mais FIXÉE ici plutôt qu'héritée du démon — une
     * configuration d'hôte qui la relèverait rendait à nouveau les files de /dev/mqueue (hors
     * tmpfs, comptées dans le cgroup) assez grosses pour pousser l'OOM vers le superviseur. Avec
     * les attributs par défaut (10 messages de 8 Kio), une dizaine de files par UID.
     */
    static final long MSGQUEUE_BYTES = 819_200;

    /**
     * RLIMIT_CORE du conteneur (soft = hard), posé DÈS SON DÉMARRAGE — le superviseur pose la
     * même borne sur chacun de ses lancements ({@code forbid_core_dumps}). La valeur 1, et non
     * 0, est la seule que le noyau traite à part quand {@code core_pattern} est un TUBE
     * ({@code |/usr/share/apport/apport…}, {@code |systemd-coredump…}, courant sur les hôtes) :
     * il refuse alors de lancer ce programme, qui s'exécute sur l'HÔTE, hors du conteneur. À 0,
     * le tube était quand même invoqué : un code soumis qui plante en boucle faisait tourner
     * apport ou systemd-coredump sur l'hôte à chaque cas. Un fichier core, lui, est limité à un
     * octet, donc jamais écrit.
     */
    static final long CORE_LIMIT_BYTES = 1;

    /**
     * Plafond de CHAQUE flux des journaux relus (stdout = JSON du superviseur, stderr) ; il
     * empêche qu'une régression du superviseur ne devienne un épuisement du tas du service, qui
     * lit ces journaux en mémoire. Il doit couvrir le pire cas LÉGITIME : le JSON du mode exec
     * porte QUATRE sorties (compile et run, stdout et stderr). Chacune est lue à 1,2 Mo au plus
     * ({@code EXEC_OUTPUT_CAP}) puis bornée à 2,4 M caractères échappés ({@code bound_json}) ; le
     * pire mélange — caractères de contrôle (1 octet lu, 6 écrits) et U+FFFD (1 octet lu, 3
     * écrits) — donne 4,32 Mo par sortie, 17,3 Mo pour le JSON. À 16 Mio, un « Exécuter » à la
     * compilation bavarde dépassait le plafond : 502 « sans verdict ». 32 Mio laissent la marge
     * (vérifié contre supervisor.py par DockerEvaluatorTest). En mémoire, les trames sont
     * copiées une à une à la réception (docker-java réutilise son tableau), puis assemblées une
     * fois — l'avantage sur ByteArrayOutputStream est l'absence de tampon qui double — en un tableau de la
     * taille exacte, et Jackson lit ce tableau sans chaîne intermédiaire : au pire ~35 Mo le
     * temps de l'assemblage (trames + tableau, 2 × 17,3 Mo), puis 17,3 Mo et l'arbre JSON (les
     * quatre sorties décodées, ~1,2 M caractères chacune au plus) — contre ~85 Mo avant (tampon
     * doublé à 32 Mio, chaîne UTF-16, copie), à multiplier par les exécutions simultanées sous un
     * tas de 256 Mo.
     */
    static final int LOG_CAP_BYTES = 32 * 1024 * 1024;

    /**
     * Options du pilote json-file, FIXÉES par conteneur : elles priment sur les log-opts du démon,
     * qui ne complète que les clés absentes. Un seul fichier (rien n'est perdu par rotation) de
     * 128 Mo au plus, et l'écriture BLOQUANTE : en {@code non-blocking}, réglage courant d'un
     * démon, Docker jette des messages quand son tampon est plein et le verdict relu est troué.
     * Taille : le superviseur borne ce qu'il émet (en mode exec, QUATRE sorties de 1,2 Mo
     * d'octets LUS, jusqu'à 4,32 Mo chacune une fois décodées et échappées — mélange de
     * caractères de contrôle, 6 octets, et de U+FFFD, 3 octets, sous le plafond en caractères de
     * bound_json —, soit 17,3 Mo ; 64 Kio par cas en notation, cas plafonnés à 100 : quelques
     * Mio), et l'enveloppe du pilote multiplie au pire par 6 (un caractère de contrôle ou
     * {@code <} devient un échappement Unicode de six caractères) ; 128 Mo laisse
     * la marge. Une régression du superviseur au-delà de {@link #LOG_CAP_BYTES} par flux reste
     * vue par le plafond de lecture.
     */
    static final Map<String, String> LOG_OPTS =
            Map.of("max-size", "128m", "max-file", "1", "mode", "blocking");

    private final String dockerHost;
    private final long memoryBytes;
    private final long pidsLimit;
    private final long nanoCpus;
    private final Duration responseTimeout;
    /**
     * Délai de lecture des journaux d'un conteneur terminé (le verdict). Compté dans
     * {@code ORPHAN_GRACE_MS} et dans le miroir de core ({@code ExecutionClient.
     * CONTAINER_LIFECYCLE_MS}) : le changer impose de revoir les deux. Modifiable par les tests
     * seulement.
     */
    Duration logReadTimeout = Duration.ofSeconds(30);
    /** Plafond des journaux relus, par flux. Modifiable par les tests seulement. */
    int logCapBytes = LOG_CAP_BYTES;
    /**
     * Conteneurs EN VOL de cette instance, pour {@link #removeInFlight()} : à l'arrêt du service,
     * rien ne garantit que le {@code finally} de {@link #run} aille au bout avant la fin de la JVM.
     */
    private final Set<String> inFlight = ConcurrentHashMap.newKeySet();

    /** Conteneurs en vol de CETTE instance (copie) : un test n'agit que sur les siens. */
    Set<String> inFlightContainers() {
        return Set.copyOf(inFlight);
    }
    /** Arrêt du service engagé : plus aucun conteneur n'est lancé (cf. removeInFlight). */
    private volatile boolean closed;
    private volatile DockerClient client;
    private volatile DockerClient waitClient;

    public DockerSandbox(String dockerHost, long memoryMb, long pidsLimit, double cpus) {
        this(dockerHost, memoryMb, pidsLimit, cpus, RESPONSE_TIMEOUT);
    }

    /** Pour les tests : délai de réponse raccourci. */
    DockerSandbox(String dockerHost, long memoryMb, long pidsLimit, double cpus, Duration responseTimeout) {
        // Bornes refusées AU DÉMARRAGE : Docker lit 0 (et -1 pour les PID) comme « illimité ».
        // Un SANDBOX_MEMORY_MB, SANDBOX_PIDS_LIMIT ou SANDBOX_CPUS à 0 lançait donc des
        // conteneurs de notation sans borne mémoire, PID ou CPU, sans que rien ne le signale ;
        // une mémoire négative faisait échouer chaque notation en 502.
        if (memoryMb < MIN_MEMORY_MB) {
            throw new IllegalArgumentException("Limite du bac à sable invalide : "
                    + "app.sandbox.memory-mb (SANDBOX_MEMORY_MB) doit valoir au moins "
                    + MIN_MEMORY_MB + " Mo (minimum de Docker), reçu " + memoryMb);
        }
        if (memoryMb > MAX_MEMORY_MB) {
            throw new IllegalArgumentException("Limite du bac à sable invalide : "
                    + "app.sandbox.memory-mb (SANDBOX_MEMORY_MB) doit valoir au plus "
                    + MAX_MEMORY_MB + " Mo (au-delà, la taille en octets déborde), reçu " + memoryMb);
        }
        if (pidsLimit < 1) {
            throw new IllegalArgumentException("Limite du bac à sable invalide : "
                    + "app.sandbox.pids-limit (SANDBOX_PIDS_LIMIT) doit valoir au moins 1 "
                    + "(0 et -1 signifient « illimité » pour Docker), reçu " + pidsLimit);
        }
        // Docker traduit NanoCPUs en quota CFS sur une période de 100 ms : quota = nanos × 100 000
        // / 1e9 µs. Sous 10 000 nanoCPU, le quota vaut 0 — AUCUNE borne CPU (« max » en
        // cgroup v2) ; sous 0,01 CPU, il passe sous 1 ms, que le noyau refuse (EINVAL) : chaque
        // démarrage de conteneur échouait, donc chaque notation en 502. Nul et négatif donnent
        // nanos ≤ 0 et tombent sous le même plancher.
        if (!Double.isFinite(cpus)) {
            throw new IllegalArgumentException("Limite du bac à sable invalide : "
                    + "app.sandbox.cpus (SANDBOX_CPUS) doit être un nombre fini, reçu " + cpus);
        }
        long nanos = (long) (cpus * 1_000_000_000L);
        if (nanos < MIN_NANO_CPUS) {
            throw new IllegalArgumentException("Limite du bac à sable invalide : "
                    + "app.sandbox.cpus (SANDBOX_CPUS) doit valoir au moins 0,01 (quota CFS "
                    + "minimal de 1 ms ; 0 signifie « illimité » pour Docker), reçu " + cpus);
        }
        this.dockerHost = dockerHost == null || dockerHost.isBlank() ? defaultDockerHost() : dockerHost;
        this.memoryBytes = memoryMb * 1024 * 1024;
        this.pidsLimit = pidsLimit;
        this.nanoCpus = nanos;
        this.responseTimeout = responseTimeout;
    }

    /**
     * NanoCPUs appliqués, plafonnés au nombre de CPU de l'hôte (lu une fois : préchauffage par
     * {@link OrphanSweeper}, ou première exécution) ; {@code null} tant que la lecture n'a pas
     * réussi.
     */
    private volatile Long cappedNanoCpus;
    /** Une lecture de {@code /info} est en cours : les autres exécutions ne l'attendent pas. */
    private final AtomicBoolean cpuReadInFlight = new AtomicBoolean();
    /** Échéance ({@link #nanoClock}) avant laquelle une lecture en échec n'est pas retentée. */
    private volatile long cpuReadRetryAtNs;
    /** Une lecture a échoué : {@link #cpuReadRetryAtNs} s'applique. */
    private volatile boolean cpuReadFailed;
    /** Délai avant de retenter une lecture de {@code /info} en échec. */
    static final Duration CPU_READ_RETRY = Duration.ofSeconds(60);
    /** Horloge monotone ; remplaçable par les tests seulement. */
    java.util.function.LongSupplier nanoClock = System::nanoTime;

    /** Un CPU : tout hôte en a au moins un, donc toujours accepté par le démon. */
    static final long ONE_CPU_NANOS = 1_000_000_000L;

    /**
     * Le démon REFUSE à la création un NanoCPUs au-delà de ses propres CPU (« Range of CPUs is
     * from 0.01 to N.00 ») : avec SANDBOX_CPUS=2.0 sur un hôte à 1 vCPU, chaque exécution
     * répondait 502. Une fois le nombre de CPU de l'hôte (NCPU) connu, la valeur configurée y
     * est plafonnée : limite effective — tout l'hôte —, au lieu d'un refus.
     *
     * <p>Tant que NCPU est INCONNU (lecture en cours — préchauffage ou autre exécution —, ou dans les
     * {@link #CPU_READ_RETRY} qui suivent un échec), la valeur rendue est
     * {@code min(SANDBOX_CPUS, 1 CPU)} : toujours acceptée par le démon, et toujours une borne,
     * seulement plus stricte. Rendre la valeur configurée faisait échouer en 502 les
     * corrections relancées au redémarrage sur un hôte sous-dimensionné — tentatives supprimées.
     *
     * <p>Lecture PRÉCHAUFFÉE hors du fil principal ({@link #warmUpCpuLimit}, au premier passage
     * d'{@link OrphanSweeper}) : le service démarre sans démon joignable, et la première
     * exécution trouve d'ordinaire NCPU déjà lu. Sinon, AU PLUS UN appel {@code /info} par
     * exécution, sans jamais attendre celui d'une autre : une seule lecture à la fois, hors
     * verrou ; en échec (démon muet sur {@code /info}, réponse sans NCPU), l'échec est retenu
     * {@link #CPU_READ_RETRY} avant une nouvelle tentative.
     */
    long effectiveNanoCpus(DockerClient docker) {
        Long cached = cappedNanoCpus;
        if (cached != null) {
            return cached;
        }
        long unknown = Math.min(nanoCpus, ONE_CPU_NANOS);
        if (recentCpuReadFailure()) {
            return unknown;   // échec récent : pas de nouvelle tentative avant l'échéance
        }
        if (!cpuReadInFlight.compareAndSet(false, true)) {
            return unknown;   // lecture déjà en cours (préchauffage ou autre exécution) : ne pas l'attendre
        }
        try {
            return readUnderFlag(docker, unknown);
        } finally {
            cpuReadInFlight.set(false);
        }
    }

    /**
     * Lecture par le détenteur du drapeau. Cache ET échéance d'échec relus d'abord : la lecture
     * précédente a pu réussir ou échouer entre la première vérification et l'obtention du
     * drapeau — sans cette relecture, une exécution relançait aussitôt un {@code /info} qui
     * venait d'échouer. Package-private : seule cette fenêtre de course n'a pas d'autre accès.
     */
    long readUnderFlag(DockerClient docker, long unknown) {
        Long cached = cappedNanoCpus;
        if (cached != null) {
            return cached;
        }
        if (recentCpuReadFailure()) {
            return unknown;
        }
        Long read = readCappedNanoCpus(docker);
        if (read == null) {
            cpuReadRetryAtNs = nanoClock.getAsLong() + CPU_READ_RETRY.toNanos();
            cpuReadFailed = true;
            return unknown;
        }
        cappedNanoCpus = read;
        return read;
    }

    private boolean recentCpuReadFailure() {
        return cpuReadFailed && nanoClock.getAsLong() - cpuReadRetryAtNs < 0;
    }

    /**
     * Préchauffe la lecture du nombre de CPU de l'hôte (cf. {@link #effectiveNanoCpus}). Appelé
     * par {@link OrphanSweeper}, sur le fil du planificateur : jamais sur le fil principal, et
     * un échec y est inoffensif (valeur prudente gardée, nouvelle tentative plus tard).
     */
    public void warmUpCpuLimit() {
        try {
            effectiveNanoCpus(client());
        } catch (RuntimeException e) {
            log.debug("Préchauffage du nombre de CPU de l'hôte impossible : {}", e.getMessage());
        }
    }

    /** NanoCPUs plafonnés au nombre de CPU du démon, ou {@code null} si illisible. */
    private Long readCappedNanoCpus(DockerClient docker) {
        Integer hostCpus;
        try {
            hostCpus = docker.infoCmd().exec().getNCPU();
        } catch (RuntimeException e) {
            log.debug("Nombre de CPU du démon illisible ({}) : au plus 1 CPU en attendant",
                    e.getMessage());
            return null;
        }
        if (hostCpus == null || hostCpus < 1) {
            return null;
        }
        long hostNanos = hostCpus * 1_000_000_000L;
        long effective = nanoCpus;
        if (nanoCpus > hostNanos) {
            log.warn("app.sandbox.cpus (SANDBOX_CPUS) = {} dépasse les {} CPU de l'hôte Docker : "
                    + "plafonné à {} (le démon refuserait sinon chaque conteneur de notation)",
                    nanoCpus / 1e9, hostCpus, hostCpus);
            effective = hostNanos;
        }
        return effective;
    }

    /**
     * Octets d'un flux de journaux, gardés trame par trame : un {@code ByteArrayOutputStream}
     * double sa capacité en grandissant (ancien et nouveau tableau coexistent le temps de la
     * copie) et finit jusqu'à deux fois trop grand. Ici, les trames sont copiées une à une à la
     * réception (docker-java réutilise son tableau), puis assemblées une fois, à la taille exacte :
     * l'avantage est l'absence de tampon qui double.
     */
    static final class Chunks {
        private final List<byte[]> parts = new java.util.ArrayList<>();
        private int size;

        /**
         * COPIE la trame : docker-java peut RÉUTILISER le tableau d'une trame pour la suivante
         * (tampon de lecture du flux multiplexé). Garder la référence faisait relire, à
         * l'assemblage, les octets d'une trame ULTÉRIEURE à la place des premiers : JSON
         * corrompu dès qu'une sortie tenait sur plusieurs trames (« Réponse du runner
         * illisible », 502). Le ByteArrayOutputStream d'avant copiait déjà à l'écriture.
         */
        void add(byte[] part) {
            parts.add(part.clone());
            size += part.length;
        }

        int size() {
            return size;
        }

        byte[] toByteArray() {
            byte[] all = new byte[size];
            int at = 0;
            for (byte[] part : parts) {
                System.arraycopy(part, 0, all, at, part.length);
                at += part.length;
            }
            parts.clear();
            return all;
        }
    }

    /** Plus petite mémoire de conteneur que Docker accepte (6 Mo). */
    static final long MIN_MEMORY_MB = 6;
    /** Plus grande mémoire dont la taille en octets tient dans un {@code long}. */
    static final long MAX_MEMORY_MB = Long.MAX_VALUE / (1024 * 1024);
    /** 0,01 CPU : plus petit quota CFS accepté par le noyau (1 ms sur la période de 100 ms). */
    static final long MIN_NANO_CPUS = 10_000_000;

    /** Pour les tests : client Docker injecté (aucune résolution d'hôte). */
    DockerSandbox(DockerClient client, long memoryMb, long pidsLimit, double cpus) {
        this("tcp://injecte-pour-les-tests", memoryMb, pidsLimit, cpus);
        this.client = client;
        this.waitClient = client;
    }

    /** Espace de travail du job (sources, artefacts de build) : 60 % de la mémoire, ≥ 256 Mo. */
    long boxSizeMb() {
        return Math.max(256, memoryBytes / (1024 * 1024) * 60 / 100);
    }

    /** {@code /tmp} : exigé en dur par certains outils (hsperfdata de la JVM, mono, sort). */
    long tmpSizeMb() {
        return Math.max(32, memoryBytes / (1024 * 1024) * 6 / 100);
    }

    /** {@code /dev/shm} : monté d'office par Docker, borné ici pour rester dans le cgroup. */
    long shmSizeMb() {
        return Math.max(16, memoryBytes / (1024 * 1024) * 2 / 100);
    }

    /**
     * Tmpfs du noteur ({@link #GRADER_FS}) : 15 % de la mémoire, au moins 128 Mo — cache Go du
     * noteur (48 Mo à froid) plus la compilation d'un noteur et ses fichiers. Seuls root et le
     * noteur y écrivent.
     */
    long graderSizeMb() {
        return Math.max(128, memoryBytes / (1024 * 1024) * 15 / 100);
    }

    /** Démon local par défaut selon l'OS (dev Windows : npipe ; Linux/conteneur : socket Unix). */
    static String defaultDockerHost() {
        String os = System.getProperty("os.name", "").toLowerCase(java.util.Locale.ROOT);
        return os.contains("win") ? "npipe:////./pipe/docker_engine" : "unix:///var/run/docker.sock";
    }

    // Initialisation PARESSEUSE : le service doit démarrer même sans démon Docker ; chaque
    // exécution (tous langages) échoue alors en 502 « sandbox indisponible », sans bloquer le reste.
    private DockerClient client() {
        DockerClient current = client;
        if (current != null) {
            return current;
        }
        synchronized (this) {
            if (client == null) {
                client = newClient(responseTimeout);
            }
            return client;
        }
    }

    /**
     * Client réservé à {@code /wait} : le démon n'y écrit RIEN avant la fin du conteneur (jusqu'à
     * {@code DockerEvaluator.MAX_WALL_MS}), un délai de réponse le couperait. L'attente est bornée
     * côté appelant par {@code awaitStatusCode(wall)}, puis le {@code finally} de {@link #run}
     * détruit le conteneur, ce qui ferme le flux.
     */
    private DockerClient waitClient() {
        DockerClient current = waitClient;
        if (current != null) {
            return current;
        }
        synchronized (this) {
            if (waitClient == null) {
                waitClient = newClient(null);
            }
            return waitClient;
        }
    }

    private DockerClient newClient(Duration responseTimeout) {
        var config = DefaultDockerClientConfig.createDefaultConfigBuilder()
                .withDockerHost(dockerHost)
                .build();
        var http = new ZerodepDockerHttpClient.Builder()
                .dockerHost(config.getDockerHost())
                .connectionTimeout(CONNECTION_TIMEOUT);
        if (responseTimeout != null) {
            http.responseTimeout(responseTimeout);
        }
        return DockerClientImpl.getInstance(config, http.build());
    }

    /** Le démon répond-il ? (gating des tests d'intégration et messages d'erreur clairs) */
    public boolean available() {
        try {
            client().pingCmd().exec();
            return true;
        } catch (RuntimeException e) {
            return false;
        }
    }

    /**
     * Supprime les conteneurs runner laissés par une instance précédente (JVM tuée pendant une
     * notation : son {@code finally} de nettoyage n'a jamais tourné). Appelé par
     * {@link OrphanSweeper}, hors du démarrage du service ; sans effet si le démon est injoignable
     * ou muet (délais du client).
     */
    public int removeOrphans() {
        int removed = 0;
        try {
            // Plusieurs instances peuvent partager le démon (pile e2e + dev, ou un update.sh
            // pendant une correction) : balayer tout ce qui porte l'étiquette tuait une notation
            // EN VOL — 502, tentative supprimée. Le filtre par ÂGE (removable) l'empêche, quel
            // que soit le statut, « running » compris : au-delà de ORPHAN_GRACE_MS, aucune
            // notation ne peut plus posséder le conteneur. Sans « running », un conteneur dont la
            // JVM est morte pendant l'exécution (et dont le code tourne encore) n'était jamais
            // ramassé.
            List<com.github.dockerjava.api.model.Container> orphans = client().listContainersCmd()
                    .withShowAll(true)
                    .withLabelFilter(Map.of(RUNNER_LABEL, "1"))
                    // Filtrés PAR ÂGE plus bas (removable) : terminé ou « created », un conteneur
                    // récent appartient peut-être encore à une notation en cours. Un conteneur
                    // resté « created » (JVM tuée entre create et start)
                    // n'est en revanche ramassé par personne : il n'appartient pas au projet
                    // compose, donc ni `compose up --remove-orphans` ni `docker image prune`
                    // (deploy/update.sh) ne le voient — il s'accumulerait indéfiniment.
                    .withStatusFilter(List.of("created", "running", "exited", "dead"))
                    .exec();
            for (com.github.dockerjava.api.model.Container container : orphans) {
                if (!removable(container)) {
                    continue;
                }
                try {
                    client().removeContainerCmd(container.getId()).withForce(true).exec();
                    removed++;
                } catch (RuntimeException e) {
                    log.warn("Conteneur orphelin {} non supprimé : {}", container.getId(), e.getMessage());
                }
            }
            if (removed > 0) {
                log.info("{} conteneur(s) runner orphelin(s) supprimé(s)", removed);
            }
        } catch (RuntimeException e) {
            log.debug("Balayage des conteneurs orphelins impossible : {}", e.getMessage());
        }
        return removed;
    }

    /**
     * Âge minimal d'un conteneur runner avant de le balayer, QUEL QUE SOIT son statut : au-delà,
     * plus aucune notation ne peut le posséder. Vie maximale d'un conteneur, comptée depuis sa
     * date de création chez le démon : cinq appels bornés par {@link #RESPONSE_TIMEOUT} (réponse
     * du create, copie, start, puis après le mur {@code exitCodeIfStopped} et {@code oomKilled}),
     * le mur lui-même ({@code DockerEvaluator.MAX_WALL_MS}, 15 min), la lecture des journaux
     * (30 s) et six établissements de connexion ({@link #CONNECTION_TIMEOUT} : copie, start,
     * wait, deux inspections, journaux) — soit 900 + 30 + 5 × 60 + 6 × 5 = 1 260 s, 21 min ;
     * 25 min laissent de la marge. Décompte PRUDENT : les connexions de {@code /wait} et des
     * journaux tombent déjà dans leurs attentes bornées (le mur, la lecture des journaux) et
     * sont comptées deux fois. Des sept appels au démon hors mur que compte core, deux sortent
     * de cette vie : {@code /info} ({@link #effectiveNanoCpus}) la PRÉCÈDE, et la suppression
     * du {@code finally} la termine.
     */
    static final long ORPHAN_GRACE_MS = 25 * 60_000;

    /**
     * Ce conteneur orphelin peut-il être supprimé maintenant ? Seulement s'il a dépassé
     * {@link #ORPHAN_GRACE_MS}, même TERMINÉ : entre la fin du conteneur et la lecture de ses
     * journaux, la notation qui le possède en a encore besoin. Le balayer à cet instant (une
     * autre instance qui démarre, un {@code ./gradlew test} pendant que la pile e2e corrige)
     * rendait « image absente », donc un 502 et une tentative supprimée. « created », lui, est
     * aussi la fenêtre create → start d'une autre instance. Date inconnue : on s'abstient.
     */
    static boolean removable(com.github.dockerjava.api.model.Container container) {
        return removable(container, System.currentTimeMillis());
    }

    /** Même règle à l'instant {@code nowMs} donné (borne exacte testable sans horloge). */
    static boolean removable(com.github.dockerjava.api.model.Container container, long nowMs) {
        Long createdSeconds = container.getCreated();
        if (createdSeconds == null || createdSeconds <= 0) {
            return false;
        }
        return nowMs - createdSeconds * 1000L >= ORPHAN_GRACE_MS;
    }

    public boolean imagePresent(String image) {
        try {
            client().inspectImageCmd(image).exec();
            return true;
        } catch (NotFoundException e) {
            return false;
        } catch (RuntimeException e) {
            return false;
        }
    }

    /**
     * Crée le conteneur, y copie {@code files} (chemins relatifs à {@code /box}), l'exécute et
     * renvoie sa sortie. {@code wallTimeoutMs} borne la vie TOTALE du conteneur (compilations
     * comprises) : au-delà, il est tué et la notation échoue proprement.
     */
    public ContainerRun run(String image, Map<String, String> files, long wallTimeoutMs) {
        DockerClient docker;
        try {
            docker = client();
        } catch (RuntimeException e) {
            throw new SandboxException("Démon Docker injoignable (" + dockerHost + ")", e);
        }

        String containerId = null;
        try {
            HostConfig hostConfig = HostConfig.newHostConfig()
                    .withNetworkMode("none")
                    .withMemory(memoryBytes)
                    .withMemorySwap(memoryBytes)
                    .withPidsLimit(pidsLimit)
                    .withNanoCPUs(effectiveNanoCpus(docker))
                    // Écritures de l'UID étudiant CONFINÉES aux trois premiers tmpfs bornés
                    // ci-dessous (le quatrième, GRADER_FS, lui est fermé)
                    // (comptés dans la mémoire du conteneur) : les images verrouillent leurs
                    // répertoires monde-inscriptibles (/var/tmp, /go, cargo… — cf. Dockerfiles),
                    // il ne reste donc que /box, /tmp et /dev/shm (plus /dev/mqueue, monté
                    // d'office par Docker : files POSIX bornées par RLIMIT_MSGQUEUE, vidées par
                    // le superviseur entre deux cas) — le code étudiant ne peut pas
                    // remplir le disque de l'hôte. (`ReadonlyRootfs` ferait pareil en plus strict, mais le
                    // démon refuse alors TOUT `docker cp`, même vers un tmpfs.) /box porte le job
                    // ET les artefacts de compilation (cible cargo, GOCACHE…) donc PAS de noexec ;
                    // /tmp couvre les outils qui l'exigent en dur (JVM hsperfdata, mono, sort…).
                    // Tailles DÉRIVÉES de la mémoire du conteneur : un tmpfs est compté dans
                    // le cgroup, les coder en dur les faisait occuper jusqu'à 83 % de la
                    // mémoire quand SANDBOX_MEMORY_MB est abaissé (1 Go en prod).
                    .withTmpFs(Map.of(
                            // `exec` EXPLICITE : les tmpfs Docker sont noexec par défaut, et les
                            // binaires de test compilés (Go/Rust/C/C++) s'exécutent depuis /box.
                            // `nr_inodes` : `size=` ne borne que les OCTETS. Un fichier vide
                            // coûte quand même de la mémoire noyau (inode + entrée de
                            // répertoire), comptée dans le cgroup — cf. BOX_INODES.
                            "/box", "rw,nosuid,exec,size=" + boxSizeMb() + "m,nr_inodes=" + BOX_INODES,
                            "/tmp", "rw,nosuid,noexec,size=" + tmpSizeMb() + "m,nr_inodes=" + TMP_INODES,
                            // Docker monte TOUJOURS /dev/shm (tmpfs 1777, 64 Mo par défaut) :
                            // sans cette entrée, il échappait à l'inventaire des points
                            // d'écriture de l'UID étudiant. Borné et noexec comme /tmp.
                            "/dev/shm", "rw,nosuid,noexec,size=" + shmSizeMb() + "m,nr_inodes="
                                    + SHM_INODES,
                            // Fichiers du NOTEUR : compteur d'inodes à part de celui de /box
                            // (cf. GRADER_FS), fermé à tous dès le montage (mode=0700), `exec`
                            // pour son binaire.
                            GRADER_FS, "rw,nosuid,exec,mode=0700,size=" + graderSizeMb()
                                    + "m,nr_inodes=" + GRADER_INODES))
                    // IPC System V : mémoire comptée dans le cgroup mais HORS des tmpfs bornés,
                    // et qui survit au processus qui l'a créée (cf. IPC_SYSCTLS).
                    .withSysctls(IPC_SYSCTLS)
                    // Files de messages POSIX (/dev/mqueue, montée par Docker) : borne FIXÉE,
                    // pas héritée du démon (cf. MSGQUEUE_BYTES). Vidages mémoire (core) : 1,
                    // pour que le noyau n'invoque jamais un core_pattern en tube sur l'hôte
                    // (cf. CORE_LIMIT_BYTES).
                    .withUlimits(List.of(
                            new Ulimit("msgqueue", MSGQUEUE_BYTES, MSGQUEUE_BYTES),
                            new Ulimit("core", CORE_LIMIT_BYTES, CORE_LIMIT_BYTES)))
                    // Capacités : on retire TOUT puis on rend le strict nécessaire au superviseur
                    // root — chown/droits sur les fichiers du job (CHOWN, FOWNER, DAC_OVERRIDE),
                    // bascule vers les UID du couple noteur/étudiant (SETUID, SETGID) et
                    // nettoyage des groupes de processus (KILL).
                    //
                    // SYS_PTRACE N'EST PLUS ACCORDÉE. Elle servait à tracer le code soumis
                    // (strace) pour DÉTECTER une lecture du harnais — nécessaire quand le harnais
                    // vivait dans un fichier que ce code pouvait ouvrir, c'est-à-dire sur le
                    // chemin « vraie classe de test du framework », retiré de #116. Le harnais
                    // n'entre plus dans aucun processus ni fichier accessible à l'étudiant : il
                    // n'y a rien à surveiller, et le conteneur perd donc le droit de tracer quoi
                    // que ce soit.
                    //
                    // SYS_RESOURCE : seule façon de rendre IRRÉVERSIBLE le oom_score_adj à 1000
                    // posé sur chaque processus lancé (le noyau ne relève le plancher
                    // oom_score_adj_min que si l'écrivain détient cette capacité). Sans elle, le
                    // code soumis redescendait sa valeur au niveau du PID 1 et faisait tuer le
                    // superviseur par tout objet noyau tenu à faible RSS (sortie 137 mesurée :
                    // tampons de sockets, memfd, VMA). Coût : seuls les processus ROOT la
                    // détiennent — le superviseur et ce qu'il lance par preexec_compile :
                    // compilations du noteur, sonde des noms réservés, javap, et la compilation
                    // du serveur Java (classes du code soumis sur le classpath), tous déjà root
                    // avec DAC_OVERRIDE et SETUID. Elle ne lève aucune limite de cgroup. Le
                    // code soumis n'en
                    // reçoit aucune : setuid efface ses capacités, no-new-privileges l'empêche
                    // d'en regagner (CapEff à 0, mesuré).
                    .withCapDrop(Capability.ALL)
                    .withCapAdd(Capability.CHOWN, Capability.FOWNER, Capability.DAC_OVERRIDE,
                            Capability.SETUID, Capability.SETGID, Capability.KILL,
                            Capability.SYS_RESOURCE)
                    .withOomScoreAdj(SUPERVISOR_OOM_SCORE_ADJ)
                    .withSecurityOpts(List.of("no-new-privileges"))
                    // Le verdict est lu par `docker logs` : pilote json-file IMPOSÉ, et sa taille
                    // aussi (LOG_OPTS). Hérité du démon, un pilote « none », « syslog »… rendait
                    // la sortie illisible — 502 sur toutes les notations ; et le démon complète
                    // une configuration json-file avec SES log-opts pour chaque clé absente : un
                    // max-size bas réglé sur l'hôte tronquait la sortie, et une sortie tronquée
                    // après la ligne témoin est comptée « sans verdict » contre l'étudiant.
                    .withLogConfig(new LogConfig(LogConfig.LoggingType.JSON_FILE, LOG_OPTS))
                    .withAutoRemove(false);
            CreateContainerResponse created = docker.createContainerCmd(image)
                    .withHostConfig(hostConfig)
                    // Étiquette : seul moyen de RETROUVER ces conteneurs. Si la JVM meurt
                    // pendant une notation (OOM, redémarrage, update.sh), le `finally` de
                    // nettoyage ci-dessous ne s'exécute jamais et le conteneur reste en
                    // « Exited » — `OrphanSweeper` les balaie après le démarrage du service.
                    .withLabels(Map.of(RUNNER_LABEL, "1"))
                    .exec();
            containerId = created.getId();
            inFlight.add(containerId);
            // Arrêt engagé PENDANT la création : removeInFlight a pu copier l'ensemble avant cet
            // ajout, et ce conteneur lui échapperait. Testé APRÈS l'ajout — l'un des deux le voit
            // forcément ; le `finally` ci-dessous le supprime.
            if (closed) {
                throw new SandboxException("Service en cours d'arrêt : notation non lancée");
            }

            // Copier AVANT le démarrage, dans la ZONE DE TRANSIT de l'image (/opt/moodit/staging,
            // 0600 root) : `docker cp` ne sait pas écrire dans un tmpfs (l'extraction atterrit
            // dans la couche image, masquée par le montage). Au démarrage, le superviseur attend
            // la sentinelle .ready (dernière entrée du tar) puis DÉPLACE le job dans le tmpfs
            // /box, seul endroit où le code étudiant écrit.
            try {
                docker.copyArchiveToContainerCmd(containerId)
                        .withTarInputStream(new ByteArrayInputStream(tarOf(files)))
                        .withRemotePath("/opt/moodit")
                        .exec();
            } catch (NotFoundException e) {
                // 404 PENDANT LA COPIE : soit le conteneur vient d'être supprimé par l'arrêt du
                // service, soit le chemin de destination manque — l'image n'est pas une image
                // runner (préfixe ou étiquette mal réglés). Ni l'un ni l'autre n'est un
                // conteneur « disparu » ni une image absente.
                if (closed) {
                    throw new SandboxException(
                            "Service en cours d'arrêt : conteneur de notation supprimé", e);
                }
                throw new SandboxException("Zone de transit /opt/moodit absente de l'image " + image
                        + " (image non runner ? vérifier SANDBOX_IMAGE_PREFIX et "
                        + "SANDBOX_IMAGE_TAG)", e);
            }

            docker.startContainerCmd(containerId).exec();

            // Callbacks FERMÉS dans tous les cas : un rappel non fermé gardait sa connexion au
            // démon et son fil de lecture ouverts indéfiniment (attente expirée, journaux lents).
            Integer status;
            long waitStarted = System.nanoTime();
            try (WaitContainerResultCallback waitCallback =
                         waitClient().waitContainerCmd(containerId).start()) {
                status = waitCallback.awaitStatusCode(wallTimeoutMs, TimeUnit.MILLISECONDS);
            } catch (DockerClientException e) {
                if (e.getCause() instanceof InterruptedException) {
                    throw e;   // arrêt du service : traité plus bas comme une interruption
                }
                // MUR atteint : le conteneur a tourné jusqu'au bout de son temps sans rendre de
                // verdict. Le budget du superviseur est calculé pour l'éviter ; s'il arrive, le
                // code soumis a pu y jouer un rôle — cause « sans verdict », comptée par core.
                // Seulement si le mur s'est réellement écoulé : docker-java lève la même
                // exception quand le flux d'attente se coupe (démon redémarré, connexion
                // perdue), et ces pannes-là ne doivent rien coûter à l'étudiant.
                if (TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - waitStarted) < wallTimeoutMs) {
                    throw new SandboxException("Attente du conteneur de notation coupée : "
                            + e.getMessage(), e);
                }
                // Mur écoulé : le démon le confirme-t-il ? Un démon bloqué peut garder le flux
                // d'attente ouvert sans jamais notifier la fin d'un conteneur qui a rendu son
                // verdict depuis longtemps. Arrêté, on lit sa sortie comme d'habitude ;
                // inspection en échec, c'est le démon qui est en panne (« indisponible ») ; encore
                // en marche, ou état absent (rien ne prouve l'arrêt), il a tourné jusqu'au mur.
                status = exitCodeIfStopped(containerId, e);
                if (status == null) {
                    throw new NoVerdictException("Mur du conteneur de notation atteint ("
                            + wallTimeoutMs + " ms) : aucun verdict", e);
                }
            }
            // Service en cours d'ARRÊT : removeInFlight vient de supprimer ce conteneur, d'où une
            // sortie vide qui passerait pour un superviseur muet. Panne, pas « sans verdict ».
            if (closed) {
                throw new SandboxException("Service en cours d'arrêt : notation interrompue");
            }
            boolean oomKilled = oomKilled(containerId);

            // Accumuler les OCTETS puis décoder UNE fois : un caractère UTF-8 scindé entre deux
            // frames deviendrait sinon « � » dans le détail d'un verdict. Trames copiées une à
            // une à la réception (docker-java réutilise son tableau), puis assemblées une fois
            // (cf. Chunks) : l'avantage sur ByteArrayOutputStream est l'absence de tampon qui double.
            Chunks stdout = new Chunks();
            Chunks stderr = new Chunks();
            AtomicBoolean overflow = new AtomicBoolean();
            ResultCallback.Adapter<Frame> logCallback = new ResultCallback.Adapter<>() {
                @Override
                public void onNext(Frame frame) {
                    byte[] payload = frame.getPayload();
                    Chunks target = frame.getStreamType() == StreamType.STDOUT ? stdout : stderr;
                    // Au-delà du plafond, plus rien n'est gardé : le flux est lu jusqu'au bout
                    // (le rappel doit se terminer), mais la mémoire reste bornée.
                    if (target.size() + payload.length > logCapBytes) {
                        overflow.set(true);
                        return;
                    }
                    target.add(payload);
                }
            };
            try (logCallback) {
                docker.logContainerCmd(containerId)
                        .withStdOut(true)
                        .withStdErr(true)
                        .exec(logCallback);
                // Lecture INCOMPLÈTE : une sortie tronquée n'est pas un verdict. On échoue
                // franchement plutôt que de lire un JSON coupé.
                if (!logCallback.awaitCompletion(logReadTimeout.toMillis(), TimeUnit.MILLISECONDS)) {
                    throw new SandboxException("Journaux du conteneur de notation non lus en "
                            + logReadTimeout.toSeconds() + " s");
                }
            }
            // Arrêt engagé PENDANT la lecture des journaux : removeInFlight a pu supprimer le
            // conteneur en cours de lecture, et la sortie tronquée passerait pour un superviseur
            // muet — un échec compté contre l'étudiant. Panne, comme pendant l'attente.
            if (closed) {
                throw new SandboxException("Service en cours d'arrêt : journaux de notation interrompus");
            }
            // Sortie TRONQUÉE : pas un verdict non plus (même règle que la lecture incomplète).
            // Le superviseur borne ce qu'il émet : une sortie démesurée vient du conteneur.
            if (overflow.get()) {
                throw new NoVerdictException("Journaux du conteneur de notation au-delà de "
                        + logCapBytes + " octets");
            }
            return new ContainerRun(stdout.toByteArray(),
                    new String(stderr.toByteArray(), StandardCharsets.UTF_8),
                    status == null ? -1 : status, oomKilled);
        } catch (NotFoundException e) {
            // Un 404 APRÈS la copie (démarrage, attente, journaux) vise le conteneur, pas
            // l'image : supprimé en vol (arrêt du service, removeInFlight). « Image runner
            // absente » égarait le diagnostic. Le 404 de la copie est traité à part, plus haut.
            if (containerId != null) {
                throw new SandboxException(closed
                        ? "Service en cours d'arrêt : conteneur de notation supprimé"
                        : "Conteneur de notation disparu pendant la notation", e);
            }
            throw new SandboxException("Image runner absente : " + image
                    + " — construire les images (docker/runners/build.sh)", e);
        } catch (SandboxException e) {
            throw e;
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw new SandboxException("Notation interrompue", e);
        } catch (RuntimeException | IOException e) {
            // docker-java enveloppe l'InterruptedException de son attente dans une
            // DockerClientException SANS rétablir le drapeau : le catch ci-dessus ne la voyait
            // jamais, et l'interruption (arrêt du service) était perdue.
            if (e.getCause() instanceof InterruptedException) {
                Thread.currentThread().interrupt();
                throw new SandboxException("Notation interrompue", e);
            }
            throw new SandboxException("Échec du conteneur de notation : " + e.getMessage(), e);
        } finally {
            if (containerId != null) {
                // Drapeau d'interruption LEVÉ le temps de la suppression : les deux catch
                // ci-dessus viennent de le rétablir, et un appel au démon sur un fil interrompu
                // échoue aussitôt (le canal du socket se ferme à l'interruption). Le conteneur
                // restait alors vivant, sans propriétaire, jusqu'à son mur de 15 min — hors du
                // compte du limiteur de l'instance suivante. Le drapeau est rétabli ensuite :
                // l'appelant doit toujours voir l'interruption.
                boolean interrupted = Thread.interrupted();
                try {
                    docker.removeContainerCmd(containerId).withForce(true).exec();
                } catch (RuntimeException e) {
                    log.warn("Nettoyage du conteneur {} échoué : {}", containerId, e.getMessage());
                } finally {
                    inFlight.remove(containerId);
                    if (interrupted) {
                        Thread.currentThread().interrupt();
                    }
                }
            }
        }
    }

    /**
     * Code de sortie d'un conteneur déjà ARRÊTÉ, {@code null} s'il tourne encore. Appelé quand
     * l'attente expire au mur. Une inspection en échec est une panne du démon :
     * {@link SandboxException} (cause « indisponible »), jamais un échec compté contre l'étudiant.
     * Un état absent, ou sans indicateur de marche, vaut « encore en marche » : rien ne prouve
     * l'arrêt, et conclure à tort à l'arrêt ouvrirait un essai non compté.
     */
    private Integer exitCodeIfStopped(String containerId, RuntimeException waitFailure) {
        InspectContainerResponse.ContainerState state;
        try {
            state = client().inspectContainerCmd(containerId).exec().getState();
        } catch (RuntimeException e) {
            e.addSuppressed(waitFailure);
            throw new SandboxException("Conteneur de notation au mur, inspection en échec : "
                    + e.getMessage(), e);
        }
        if (state == null || !Boolean.FALSE.equals(state.getRunning())) {
            return null;
        }
        log.warn("Attente du conteneur {} expirée au mur alors qu'il était arrêté : démon muet",
                containerId);
        Long exitCode = state.getExitCodeLong();
        return exitCode == null ? -1 : exitCode.intValue();
    }

    /**
     * {@code State.OOMKilled} du conteneur, lu avant sa suppression (#116, S3). Un échec de lecture
     * n'empêche pas la notation : faux, et c'est journalisé.
     */
    private boolean oomKilled(String containerId) {
        try {
            return Boolean.TRUE.equals(
                    client().inspectContainerCmd(containerId).exec().getState().getOOMKilled());
        } catch (RuntimeException e) {
            log.warn("État OOMKilled du conteneur {} illisible : {}", containerId, e.getMessage());
            return false;
        }
    }

    /**
     * Supprime les conteneurs encore en vol. Appelé à l'ARRÊT du service (méthode de destruction
     * du bean, cf. {@code SandboxBeans}) : la suppression vivait seulement dans le {@code finally}
     * d'un fil de requête, que la JVM n'attend pas. Un conteneur survivant tournait alors jusqu'au
     * bout de son mur (15 min), hors du compte du limiteur de l'instance suivante, et le balayeur
     * ne le ramassait qu'après {@link #ORPHAN_GRACE_MS}. Supprimer deux fois est sans effet :
     * le {@code finally} de {@link #run} tolère un conteneur déjà parti.
     */
    public int removeInFlight() {
        closed = true;
        int removed = 0;
        for (String id : List.copyOf(inFlight)) {
            try {
                client().removeContainerCmd(id).withForce(true).exec();
                removed++;
            } catch (RuntimeException e) {
                log.warn("Conteneur en vol {} non supprimé à l'arrêt : {}", id, e.getMessage());
            }
        }
        if (removed > 0) {
            log.info("{} conteneur(s) runner en vol supprimé(s) à l'arrêt", removed);
        }
        return removed;
    }

    /**
     * Tar en mémoire, extrait dans {@code /opt/moodit} : chaque fichier sous {@code staging/},
     * en 0600 root (le harnais est illisible par l'UID étudiant dès l'extraction), et la
     * sentinelle {@code staging/.ready} EN DERNIER — le superviseur ne déplace le job vers
     * {@code /box} qu'une fois toute la copie terminée.
     */
    static byte[] tarOf(Map<String, String> files) throws IOException {
        ByteArrayOutputStream buffer = new ByteArrayOutputStream();
        try (TarArchiveOutputStream tar = new TarArchiveOutputStream(buffer)) {
            tar.setLongFileMode(TarArchiveOutputStream.LONGFILE_POSIX);
            for (Map.Entry<String, String> entry : files.entrySet()) {
                writeEntry(tar, "staging/" + entry.getKey(), entry.getValue());
            }
            writeEntry(tar, "staging/.ready", "ok\n");
        }
        return buffer.toByteArray();
    }

    private static void writeEntry(TarArchiveOutputStream tar, String path, String content)
            throws IOException {
        byte[] bytes = content.getBytes(StandardCharsets.UTF_8);
        TarArchiveEntry entry = new TarArchiveEntry(path);
        entry.setSize(bytes.length);
        entry.setMode(0600);
        tar.putArchiveEntry(entry);
        tar.write(bytes);
        tar.closeArchiveEntry();
    }
}

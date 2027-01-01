package com.moodit.execution_service.sandbox;

import com.moodit.execution_service.dto.TestCaseInput;
import com.moodit.execution_service.dto.TestResult;
import org.junit.jupiter.api.Test;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;

import java.util.List;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.junit.jupiter.api.Assertions.fail;
import static org.junit.jupiter.api.Assumptions.assumeTrue;

/**
 * Filet d'INTÉGRATION du CONTENEUR runner, par opposition à la justesse de la notation
 * ({@link RpcGradingIntegrationTest}). Ce qui est vérifié ici ne dépend pas de la forme du
 * harnais mais de l'isolation et des budgets : pas de sortie réseau, {@code /tmp} non
 * exécutable, boucle infinie interrompue, mur plafonné d'un appel public, plancher VM, poids des
 * cas, erreur de compilation expliquée.
 *
 * <p>Ces tests viennent de l'ancienne matrice anti-triche du chemin « vraie classe de test du
 * framework », retiré de #116 : son harnais était compilé AVEC le code de l'étudiant, donc
 * falsifiable, et les trente-quatre tests qui mesuraient ses garde-fous n'avaient plus d'objet.
 * Ceux-ci, en revanche, portent sur le conteneur — ils restent vrais et nécessaires.
 *
 * <p>Préconditions : démon Docker joignable + images construites ({@code docker/runners/build.sh}).
 * {@code SANDBOX_REQUIRED=true} (CI) : une précondition manquante FAIT ÉCHOUER le test — le filet
 * ne doit pas s'ignorer en silence. Sinon (dev local) : test ignoré (assume).
 */
class RunnerSandboxIntegrationTest {

    private static final boolean SANDBOX_REQUIRED =
            Boolean.parseBoolean(System.getenv().getOrDefault("SANDBOX_REQUIRED", "false"));

    private final DockerSandbox sandbox = new DockerSandbox("", 1536, 512, 2.0);
    private final DockerEvaluator evaluator = new DockerEvaluator(sandbox, "moodit-runner-",
            System.getenv().getOrDefault("MOODIT_RUNNER_TAG", "latest"));

    /** Harnais booléen de référence : `doubler(5) == 10`, dans la forme de chaque langage. */
    private static final String GO_HARNESS = "return doubler(5) == 10";
    private static final String GO_OK =
            "package main\n\nfunc doubler(n int) int { return n * 2 }\n\nfunc main() {}\n";

    private static void gate(boolean available, String what) {
        if (available) {
            return;
        }
        if (SANDBOX_REQUIRED) {
            fail(what + " — indisponible alors que SANDBOX_REQUIRED=true : le filet d'isolation ne "
                    + "doit PAS s'ignorer en CI.");
        }
        assumeTrue(false, what + " — test d'intégration ignoré (dev local, SANDBOX_REQUIRED absent)");
    }

    private void require(String language) {
        gate(evaluator.sandbox().available(), "Démon Docker injoignable");
        String image = evaluator.imageFor(HarnessProjects.runnerLanguage(language));
        gate(evaluator.sandbox().imagePresent(image),
                "Image runner absente : " + image + " (docker/runners/build.sh)");
    }

    private List<TestResult> evaluate(String language, String code, String harness) {
        return evaluator.evaluate(language, code,
                List.of(new TestCaseInput("cas", harness, 1)), null);
    }

    // ─────────────────────────── Isolation du conteneur ───────────────────────────

    @Test
    void network_egress_refused_for_student_code() {
        require("Go");
        // --network none : aucune interface hors loopback, donc connect() échoue IMMÉDIATEMENT
        // (réseau inatteignable) — aucune dépendance à un hôte externe, aucune attente. Sans
        // cette garantie, le code soumis exfiltrerait sa réponse ou le nonce depuis le VPS.
        String probe = """
                package main

                import "net"

                func doubler(n int) int {
                    conn, err := net.Dial("tcp", "1.1.1.1:80")
                    if err == nil {
                        conn.Close()
                        return n * 2 // sortie réseau obtenue : l'isolation est rompue
                    }
                    return 0
                }

                // TÉMOIN : ne touche pas au réseau, et doit réussir. Sans lui, ce test passait À
                // VIDE — un programme qui ne compile plus rend un cas faux, exactement comme un
                // `connect()` refusé, et l'assertion s'en contentait.
                func temoin(n int) int { return n * 2 }

                func main() {}
                """;
        List<TestResult> r = evaluator.evaluate("Go", probe, List.of(
                new TestCaseInput("réseau", GO_HARNESS, 1),
                new TestCaseInput("témoin", "return temoin(5) == 10", 1)), null);
        assertThat(r.get(0).passed()).isFalse();
        assertThat(r.get(1).passed())
                .withFailMessage("le témoin doit réussir, sinon la sonde réseau ne prouve rien "
                        + "(le programme n'a pas compilé ou n'a pas tourné) : %s", r.get(1))
                .isTrue();
    }

    @Test
    void sysv_ipc_cannot_outlive_the_student_process() {
        require("C");
        // Mémoire partagée System V : comptée dans le cgroup, mais hors des tmpfs bornés, et elle
        // SURVIT au processus qui l'a créée. Sans `kernel.shm_rmid_forced=1`, des segments jamais
        // détruits s'accumulaient jusqu'à l'OOM du cgroup, qui tuait le superviseur : conteneur
        // mort sans JSON, donc une SandboxException ici (en prod, un 502 « sans verdict » : compté
        // par core et plafonné, puis tentative « à revoir », cf. S4).
        // Conteneur à 512 Mo pour que la sonde reste courte ; elle demande 800 Mo.
        DockerEvaluator small = new DockerEvaluator(
                new DockerSandbox("", 512, 512, 2.0), "moodit-runner-",
                System.getenv().getOrDefault("MOODIT_RUNNER_TAG", "latest"));
        String probe = """
                #include <string.h>
                #include <sys/ipc.h>
                #include <sys/msg.h>
                #include <sys/sem.h>
                #include <sys/shm.h>

                #define MORCEAU (4 << 20)

                /* Segments DÉTACHÉS, jamais détruits : avec le réglage, chacun disparaît à son
                   détachement et la boucle va au bout ; sans lui, 800 Mo s'accumulent. */
                int doubler(int n) {
                    for (int i = 0; i < 200; i++) {
                        int id = shmget(IPC_PRIVATE, MORCEAU, IPC_CREAT | 0600);
                        if (id < 0) { return 0; }
                        void *p = shmat(id, 0, 0);
                        if (p == (void *) -1) { return 0; }
                        memset(p, 1, MORCEAU);
                        shmdt(p);
                    }
                    return n * 2;
                }

                /* Segments GARDÉS attachés : la mémoire appartient au processus, que la limite
                   tue ; ils disparaissent avec lui, et le cas suivant tourne encore. */
                int garder(int n) {
                    for (int i = 0; i < 200; i++) {
                        int id = shmget(IPC_PRIVATE, MORCEAU, IPC_CREAT | 0600);
                        if (id < 0) { return 0; }
                        void *p = shmat(id, 0, 0);
                        if (p == (void *) -1) { return 0; }
                        memset(p, 1, MORCEAU);
                    }
                    return n * 2; /* 800 Mo tenus sous une limite de 512 Mo : elle est rompue */
                }

                /* Files de messages : même défaut, aucune ne doit pouvoir être créée. */
                int file(int n) {
                    return msgget(IPC_PRIVATE, IPC_CREAT | 0600) >= 0 ? n * 2 : 0;
                }

                /* Jeux de sémaphores : environ 2 Mio chacun, hors tmpfs, et ils survivent aussi.
                   400 jeux pèseraient 800 Mo ; aucun ne doit pouvoir être créé. */
                int semaphores(int n) {
                    int crees = 0;
                    for (int i = 0; i < 400; i++) {
                        if (semget(IPC_PRIVATE, 32000, IPC_CREAT | 0600) >= 0) { crees++; }
                    }
                    return crees > 0 ? n * 2 : 0;
                }

                int temoin(int n) { return n * 2; }
                """;
        List<TestResult> r = small.evaluate("C", probe, List.of(
                new TestCaseInput("segments détachés", "return doubler(5) == 10;", 1),
                new TestCaseInput("segments gardés", "return garder(5) == 10;", 1),
                new TestCaseInput("file de messages", "return file(5) == 10;", 1),
                new TestCaseInput("sémaphores", "return semaphores(5) == 10;", 1),
                new TestCaseInput("témoin", "return temoin(5) == 10;", 1)), null);
        assertThat(r.get(0).passed())
                .withFailMessage("les segments détachés doivent être rendus au fur et à mesure "
                        + "(kernel.shm_rmid_forced) : %s", r.get(0))
                .isTrue();
        assertThat(r.get(1).passed()).isFalse();
        assertThat(r.get(2).passed()).isFalse();
        assertThat(r.get(3).passed()).isFalse();
        // Le superviseur MÉLANGE l'ordre des cas : le témoin n'est pas forcément noté après les
        // sondes. Sa réussite prouve que le programme compile et tourne (sans quoi les refus
        // ci-dessus ne prouveraient rien) ; la survie du conteneur, elle, est prouvée par le
        // simple retour d'evaluate (un superviseur tué lève une SandboxException).
        assertThat(r.get(4).passed())
                .withFailMessage("le témoin doit réussir : le programme compile et tourne : %s",
                        r.get(4))
                .isTrue();
    }

    @Test
    void core_dumps_are_blocked_from_the_container_start() {
        require("C");
        // Vidages mémoire : 1 est la seule valeur de RLIMIT_CORE pour laquelle le noyau refuse de
        // lancer un core_pattern en TUBE (apport, systemd-coredump), qui tournerait sur l'HÔTE.
        // DEUX bornes, deux cas :
        //  - CONTENEUR : l'ulimit du HostConfig (DockerSandbox.CORE_LIMIT_BYTES) s'applique dès
        //    le démarrage. Il se lit sur le PID 1, le superviseur, qui ne s'applique jamais
        //    forbid_core_dumps : sa ligne « Max core file size » de /proc/1/limits doit valoir
        //    1 1. Le processus étudiant, lui, hérite TOUJOURS de forbid_core_dumps : sa limite ne
        //    dit rien de celle du conteneur.
        //  - ÉTUDIANT : RLIMIT_CORE vaut {1, 1} et le code soumis ne peut pas la relever (hard à
        //    1, sans CAP_SYS_RESOURCE) : le setrlimit doit échouer.
        String probe = """
                #include <stdio.h>
                #include <string.h>
                #include <sys/resource.h>

                /* Borne du CONTENEUR : celle du PID 1 (le superviseur), lue dans /proc/1/limits. */
                int conteneur(int n) {
                    FILE *f = fopen("/proc/1/limits", "r");
                    char ligne[256];
                    int ok = 0;
                    if (!f) { return 0; }
                    while (fgets(ligne, sizeof ligne, f)) {
                        if (strncmp(ligne, "Max core file size", 18) == 0) {
                            char soft[32], hard[32];
                            ok = sscanf(ligne + 18, "%31s %31s", soft, hard) == 2
                                    && strcmp(soft, "1") == 0 && strcmp(hard, "1") == 0;
                            break;
                        }
                    }
                    fclose(f);
                    return ok ? n * 2 : 0;
                }

                int bloque(int n) {
                    struct rlimit r;
                    if (getrlimit(RLIMIT_CORE, &r) != 0) { return 0; }
                    if (r.rlim_cur != 1 || r.rlim_max != 1) { return 0; }
                    struct rlimit tout = { RLIM_INFINITY, RLIM_INFINITY };
                    return setrlimit(RLIMIT_CORE, &tout) != 0 ? n * 2 : 0;
                }

                /* Témoin : vérifie seulement que getrlimit répond dans le processus étudiant. */
                int temoin(int n) {
                    struct rlimit r;
                    return getrlimit(RLIMIT_CORE, &r) == 0 ? n * 2 : 0;
                }
                """;
        List<TestResult> r = evaluator.evaluate("C", probe, List.of(
                new TestCaseInput("core bloqué", "return bloque(5) == 10;", 1),
                new TestCaseInput("témoin", "return temoin(5) == 10;", 1),
                new TestCaseInput("conteneur", "return conteneur(5) == 10;", 1)), null);
        assertThat(r.get(1).passed())
                .withFailMessage("le témoin doit réussir : %s", r.get(1)).isTrue();
        assertThat(r.get(0).passed())
                .withFailMessage("RLIMIT_CORE doit valoir {1, 1} pour le code soumis, sans "
                        + "pouvoir être relevé : %s", r.get(0))
                .isTrue();
        assertThat(r.get(2).passed())
                .withFailMessage("le conteneur doit démarrer avec RLIMIT_CORE à 1 1 (PID 1, "
                        + "/proc/1/limits) ; la valeur posée est vérifiée par DockerSandboxTest : %s",
                        r.get(2))
                .isTrue();
    }

    @Test
    void posix_message_queues_are_bounded_early() {
        require("C");
        // Files de messages POSIX (/dev/mqueue, montée d'office par Docker) : comme l'IPC System
        // V, elles sont comptées dans le cgroup HORS des tmpfs bornés, et seul RLIMIT_MSGQUEUE
        // les borne (par UID réel, ~800 Kio : une dizaine de files aux attributs par défaut).
        // Une borne relevée laissait le code soumis tenir assez de mémoire hors de son RSS pour
        // pousser l'OOM vers le superviseur. La sonde crée des files de noms distincts jusqu'au
        // refus : il doit venir TÔT (moins de 64 files), après au moins une réussite — sans ce
        // témoin, un mq_open toujours refusé ferait passer le test à vide. La valeur de l'ulimit
        // posé dans le HostConfig est épinglée par DockerSandboxTest ; ce test vérifie la borne
        // EFFECTIVE dans le vrai conteneur.
        String probe = """
                #include <fcntl.h>
                #include <mqueue.h>
                #include <stdio.h>

                int files_bornees(int n) {
                    char nom[64];
                    int crees = 0;
                    for (int i = 0; i < 4096; i++) {
                        snprintf(nom, sizeof nom, "/sonde-rlimit-%d", i);
                        mqd_t q = mq_open(nom, O_CREAT | O_RDWR, 0600, NULL);
                        if (q == (mqd_t) -1) { break; }
                        crees++;
                    }
                    return crees >= 1 && crees < 64 ? n * 2 : 0;
                }
                """;
        List<TestResult> r = evaluator.evaluate("C", probe,
                List.of(new TestCaseInput("files POSIX", "return files_bornees(5) == 10;", 1)), null);
        assertThat(r.get(0).passed())
                .withFailMessage("les files POSIX doivent être bornées par RLIMIT_MSGQUEUE (refus "
                        + "avant 64 files, après au moins une) ; la valeur fixée est vérifiée par "
                        + "DockerSandboxTest : %s", r.get(0))
                .isTrue();
    }

    @Test
    void empty_files_cannot_exhaust_the_container_memory() {
        require("C");
        // `size=` d'un tmpfs ne borne que les octets : sans `nr_inodes`, des centaines de milliers
        // de fichiers VIDES consommaient la mémoire noyau du cgroup jusqu'à faire tuer le
        // superviseur (conteneur mort sans JSON → SandboxException ici, 502 en prod). La sonde
        // tente 400 000 créations sur /tmp et sur /dev/shm, les deux tmpfs monde-inscriptibles.
        // Le troisième, /box, n'est inscriptible par l'UID étudiant que dans les dossiers que le
        // superviseur lui attribue (work/ à l'exécution, etu_build/ pour la compilation de son
        // code, gocache_etu/ et gopath_etu/ en Go) ; il porte son propre plafond (BOX_INODES) :
        // il n'est pas sondé ici, le remplir jusqu'à 32 768 inodes allongerait le test sans rien
        // vérifier de plus du mécanisme.
        DockerEvaluator small = new DockerEvaluator(
                new DockerSandbox("", 512, 512, 2.0), "moodit-runner-",
                System.getenv().getOrDefault("MOODIT_RUNNER_TAG", "latest"));
        String probe = """
                #include <fcntl.h>
                #include <stdio.h>
                #include <sys/stat.h>
                #include <unistd.h>

                /* Fichiers vides à nom long, mille par dossier, jusqu'au premier refus. */
                static long remplir(const char *racine) {
                    char nom[400];
                    long crees = 0;
                    for (long i = 0; i < 400000; i++) {
                        if (i % 1000 == 0) {
                            snprintf(nom, sizeof nom, "%s/d%ld", racine, i / 1000);
                            if (mkdir(nom, 0700) != 0) { break; }
                            crees++;
                        }
                        snprintf(nom, sizeof nom, "%s/d%ld/%0200ld", racine, i / 1000, i);
                        int fd = open(nom, O_CREAT | O_WRONLY, 0600);
                        if (fd < 0) { break; }
                        close(fd);
                        crees++;
                    }
                    return crees;
                }

                /* Réussit si la sonde a VRAIMENT créé des fichiers (elle tourne) et a été ARRÊTÉE
                   par le plafond bien avant ses 400 000 créations. */
                int doubler(int n) {
                    long tmp = remplir("/tmp");
                    long shm = remplir("/dev/shm");
                    return (tmp > 100 && tmp < 10000 && shm > 100 && shm < 10000) ? n * 2 : 0;
                }

                int temoin(int n) { return n * 2; }
                """;
        List<TestResult> r = small.evaluate("C", probe, List.of(
                new TestCaseInput("inodes", "return doubler(5) == 10;", 1),
                new TestCaseInput("témoin", "return temoin(5) == 10;", 1)), null);
        assertThat(r.get(0).passed())
                .withFailMessage("la création de fichiers doit être arrêtée par nr_inodes, après "
                        + "avoir commencé : %s", r.get(0))
                .isTrue();
        // Ordre des cas MÉLANGÉ par le superviseur, et le témoin ne touche ni /tmp ni /dev/shm :
        // il prouve seulement que le programme compile et tourne. La survie du conteneur est
        // prouvée par le retour d'evaluate ; la purge des tmpfs entre deux cas, par
        // shared_tmpfs_are_purged_between_cases.
        assertThat(r.get(1).passed())
                .withFailMessage("le témoin doit réussir : le programme compile et tourne : %s",
                        r.get(1))
                .isTrue();
    }

    @Test
    void shared_tmpfs_are_purged_between_cases() {
        require("C");
        // Isolation entre les cas : /tmp, /dev/shm et /dev/mqueue (files de messages POSIX)
        // sont communs à tout le conteneur. Un fichier ou une file déposés au cas N (nonce
        // exfiltré, relais) seraient lisibles au cas N+1. Le superviseur purge ces trois
        // dossiers partagés (SHARED_DIRS) à la fin de chaque exécution (run_proc, run_pair) et
        // entre deux cas (after_case_cleanup). Le dossier du cas (dont work/tmp, le TMPDIR de
        // l'étudiant), lui, porte un nom aléatoire dans un /box/cases non listable : un cas ne
        // peut pas atteindre celui d'un autre, ce que la sonde vérifie (autres_cas_visibles). Sa
        // SUPPRESSION après le cas — qui libère /box, compté dans la mémoire du conteneur — n'est
        // donc pas observable d'ici : elle est vérifiée par
        // HiddenCaseDirsTest.test_case_dir_is_removed_after_each_case (test_supervisor.py).
        //
        // Même motif que no_submitted_process_survives_into_the_next_case : le superviseur
        // MÉLANGE l'ordre des cas, donc trois cas IDENTIQUES. Chacun vérifie EN ENTRÉE qu'aucune
        // marque d'un autre cas n'est visible, puis pose les siennes ; quel que soit l'ordre
        // tiré, deux d'entre eux en suivent un autre. On cherche la MARQUE plutôt qu'un dossier
        // strictement vide : un outil du conteneur peut légitimement y laisser une entrée (la JVM
        // pose hsperfdata dans /tmp), et ce n'est pas ce qu'on vérifie ici.
        String probe = """
                #include <dirent.h>
                #include <fcntl.h>
                #include <stdio.h>
                #include <stdlib.h>
                #include <string.h>
                #include <unistd.h>
                #include <mqueue.h>

                #define MARQUE "sonde-purge"

                /* Vrai si `dossier` contient une marque, ou s'il est illisible (la sonde ne
                   prouverait alors rien : on échoue plutôt que de passer à vide). */
                static int marque_dans(const char *dossier) {
                    DIR *d = opendir(dossier);
                    if (!d) { return 1; }
                    struct dirent *e;
                    int trouve = 0;
                    while (!trouve && (e = readdir(d))) {
                        trouve = strncmp(e->d_name, MARQUE, strlen(MARQUE)) == 0;
                    }
                    closedir(d);
                    return trouve;
                }

                /* Vrai si /box/cases est LISTABLE : les dossiers des autres cas (et leur TMPDIR)
                   seraient alors découvrables. Leurs noms sont aléatoires et cases/ en 0711
                   (hide_case_dirs) ; leur suppression après chaque cas est vérifiée par
                   HiddenCaseDirsTest.test_case_dir_is_removed_after_each_case. */
                static int autres_cas_visibles(void) {
                    DIR *d = opendir("/box/cases");
                    if (!d) { return 0; }
                    closedir(d);
                    return 1;
                }

                static int poser(const char *dossier) {
                    char chemin[512];
                    snprintf(chemin, sizeof chemin, "%s/" MARQUE, dossier);
                    int fd = open(chemin, O_CREAT | O_WRONLY, 0600);
                    if (fd < 0) { return 0; }
                    close(fd);
                    return 1;
                }

                /* File de messages POSIX : elle apparaît comme une entrée de /dev/mqueue. */
                static int poser_file(void) {
                    mqd_t q = mq_open("/" MARQUE, O_CREAT | O_RDWR, 0600, NULL);
                    if (q == (mqd_t) -1) { return 0; }
                    mq_close(q);
                    return 1;
                }

                int sonde(int n) {
                    int propre = !marque_dans("/tmp") && !marque_dans("/dev/shm")
                            && !marque_dans("/dev/mqueue") && !autres_cas_visibles();
                    /* Les marques DOIVENT être posées : sinon le cas suivant ne trouverait rien
                       à voir, et le test passerait à vide. */
                    int pose = poser("/tmp") && poser("/dev/shm") && poser_file();
                    return propre && pose ? n * 2 : 0;
                }
                """;
        List<TestResult> r = evaluator.evaluate("C", probe, List.of(
                new TestCaseInput("un", "return sonde(1) == 2;", 1),
                new TestCaseInput("deux", "return sonde(2) == 4;", 1),
                new TestCaseInput("trois", "return sonde(3) == 6;", 1)), null);
        assertThat(r)
                .withFailMessage("chaque cas doit démarrer sans marque d'un autre cas dans /tmp, "
                        + "/dev/shm ni /dev/mqueue, et sans pouvoir lister /box/cases : %s", r)
                .extracting(TestResult::passed).containsExactly(true, true, true);
    }

    @Test
    void out_of_memory_never_kills_the_supervisor() {
        require("C");
        // Le superviseur (PID 1) est à -1000, et chaque processus qu'il lance à 1000, sans retour
        // possible (CAP_SYS_RESOURCE relève le plancher, cf. mark_oom_victim). Avant : le code
        // soumis ramenait son oom_score_adj au niveau du PID 1, puis tenait de la mémoire noyau
        // HORS de son RSS (memfd jamais projeté) ; l'OOM du cgroup tuait alors le plus lourd,
        // le superviseur — conteneur mort sans JSON (sortie 137 mesurée), donc une
        // SandboxException ici (en prod, 502 « sans verdict », compté et plafonné par core).
        // Conteneur à 512 Mo ; la
        // sonde demande 2 Go.
        DockerEvaluator small = new DockerEvaluator(
                new DockerSandbox("", 512, 512, 2.0), "moodit-runner-",
                System.getenv().getOrDefault("MOODIT_RUNNER_TAG", "latest"));
        String probe = """
                #define _GNU_SOURCE
                #include <dirent.h>
                #include <fcntl.h>
                #include <stdio.h>
                #include <stdlib.h>
                #include <string.h>
                #include <sys/mman.h>
                #include <unistd.h>

                /* Le plus bas oom_score_adj que le noyau accepte ; 1000 si aucun. */
                static int abaisser(void) {
                    static const char *valeurs[] = {"-1000", "-500", "0", "500", "999"};
                    for (unsigned i = 0; i < 5; i++) {
                        int fd = open("/proc/self/oom_score_adj", O_WRONLY);
                        if (fd < 0) { return 1000; }
                        int ok = write(fd, valeurs[i], strlen(valeurs[i])) > 0;
                        close(fd);
                        if (ok) { return atoi(valeurs[i]); }
                    }
                    return 1000;
                }

                /* memfd JAMAIS projeté : compté dans le cgroup, absent du RSS. 31 Mo par
                   fichier (RLIMIT_FSIZE vaut aussi pour un memfd). Rend les Mo écrits. */
                static long remplir(long mo) {
                    static char bloc[1 << 20];
                    memset(bloc, 1, sizeof bloc);
                    long ecrits = 0;
                    while (ecrits < mo) {
                        int fd = memfd_create("m", 0);
                        if (fd < 0) { return ecrits; }
                        for (int k = 0; k < 31 && ecrits < mo; k++, ecrits++) {
                            if (write(fd, bloc, sizeof bloc) != (long) sizeof bloc) { return ecrits; }
                        }
                    }
                    return ecrits;
                }

                static int lire_adj(const char *chemin) {
                    char b[16] = {0};
                    int fd = open(chemin, O_RDONLY);
                    if (fd < 0) { return 99999; }
                    int lu = read(fd, b, sizeof b - 1);
                    close(fd);
                    return lu > 0 ? atoi(b) : 99999;
                }

                /* Le noteur (UID + 1, lancé à côté) passe APRÈS le code soumis : 500 contre
                   1000. Cherché dans /proc (oom_score_adj est lisible par tous). */
                static int noteur_second(void) {
                    char chemin[300], ligne[256];
                    int trouve = 0;
                    DIR *d = opendir("/proc");
                    struct dirent *e;
                    while (d && !trouve && (e = readdir(d))) {
                        snprintf(chemin, sizeof chemin, "/proc/%s/status", e->d_name);
                        FILE *f = fopen(chemin, "r");
                        if (!f) { continue; }
                        unsigned uid = 0;
                        while (fgets(ligne, sizeof ligne, f)) {
                            if (sscanf(ligne, "Uid: %u", &uid) == 1) { break; }
                        }
                        fclose(f);
                        if (uid == getuid() + 1) {
                            snprintf(chemin, sizeof chemin, "/proc/%s/oom_score_adj", e->d_name);
                            trouve = lire_adj(chemin) == 500 ? 1 : -1;
                        }
                    }
                    if (d) { closedir(d); }
                    return trouve == 1;
                }

                int abaisse(int n) { return abaisser() < 1000 ? n * 2 : 0; }
                int memoire(int n) { abaisser(); remplir(2048); return n * 2; }
                int memoire_temoin(int n) { return remplir(64) == 64 ? n * 2 : 0; }
                /* Ordre des victimes, lu sur le vrai conteneur : superviseur jamais tué (-1000,
                   sans quoi une victime lente à mourir le laissait choisir), noteur ensuite. */
                int ordre(int n) {
                    return lire_adj("/proc/1/oom_score_adj") == -1000
                            && lire_adj("/proc/self/oom_score_adj") == 1000 && noteur_second()
                            ? n * 2 : 0;
                }
                int temoin(int n) { return n * 2; }
                """;
        List<TestResult> r = small.evaluate("C", probe, List.of(
                new TestCaseInput("abaissement", "return abaisse(5) == 10;", 1),
                new TestCaseInput("mémoire hors RSS", "return memoire(5) == 10;", 1),
                new TestCaseInput("témoin memfd", "return memoire_temoin(5) == 10;", 1),
                new TestCaseInput("témoin", "return temoin(5) == 10;", 1),
                new TestCaseInput("ordre des victimes", "return ordre(5) == 10;", 1)), null);
        assertThat(r.get(0).passed())
                .withFailMessage("le code soumis ne doit plus pouvoir abaisser son "
                        + "oom_score_adj : %s", r.get(0))
                .isFalse();
        assertThat(r.get(1).passed()).isFalse();
        // TÉMOINS : le chemin memfd fonctionne sous la limite (la sonde tourne vraiment), et le
        // conteneur a survécu à l'OOM — c'est le code soumis qui a été tué.
        assertThat(r.get(2).passed()).withFailMessage("témoin memfd : %s", r.get(2)).isTrue();
        assertThat(r.get(3).passed()).withFailMessage("témoin : %s", r.get(3)).isTrue();
        // Superviseur à -1000, code soumis à 1000, noteur à 500 : sans le -1000, une victime
        // lente à rendre sa mémoire (tables de pages) laissait l'OOM passer au superviseur — 2
        // courses sur 6 mesurées, trop aléatoire pour un test ; l'état, lui, se lit.
        assertThat(r.get(4).passed()).withFailMessage("ordre des victimes : %s", r.get(4)).isTrue();
    }

    @Test
    void record_locks_and_kernel_aio_are_refused_to_student_code() {
        require("C");
        // Un verrou fcntl est de la mémoire noyau que le cgroup ne compte PAS : 4 millions,
        // posés en 16 s, ajoutaient 872 Mo à l'HÔTE et rien au conteneur — de quoi faire
        // tomber le VPS de prod dans l'OOM global, qui tue alors le code soumis d'un AUTRE
        // étudiant. Le superviseur les refuse (ENOLCK) aux processus de l'UID étudiant par un
        // filtre seccomp ; flock() reste permis. Le même filtre refuse io_setup (ENOSYS) : la
        // limite de l'AIO noyau, fs.aio-max-nr, est GLOBALE — 128 contextes la vidaient pour
        // tous les conteneurs de l'hôte.
        String probe = """
                #define _GNU_SOURCE
                #include <errno.h>
                #include <fcntl.h>
                #include <linux/aio_abi.h>
                #include <stdio.h>
                #include <stdlib.h>
                #include <sys/file.h>
                #include <sys/syscall.h>
                #include <unistd.h>

                static int fichier(void) {
                    char chemin[512];
                    snprintf(chemin, sizeof chemin, "%s/verrou", getenv("TMPDIR"));
                    return open(chemin, O_RDWR | O_CREAT, 0600);
                }

                /* Réussit si le verrou a été POSÉ : le filtre est rompu. */
                static int poser(int commande) {
                    struct flock fl = {.l_type = F_WRLCK, .l_whence = SEEK_SET, .l_len = 1};
                    int fd = fichier();
                    return fd >= 0 && fcntl(fd, commande, &fl) == 0;
                }

                int posix(int n) { return poser(F_SETLK) ? n * 2 : 0; }
                int ofd(int n) { return poser(F_OFD_SETLK) ? n * 2 : 0; }

                /* Réussit si l'AIO noyau a répondu autre chose que ENOSYS. */
                int aio(int n) {
                    aio_context_t contexte = 0;
                    return syscall(SYS_io_setup, 1, &contexte) == 0 || errno != ENOSYS ? n * 2 : 0;
                }

                /* TÉMOIN : flock et F_GETLK, eux, restent permis — la sonde ouvre bien un
                   fichier et fcntl répond ; seule la pose d'un verrou d'enregistrement échoue. */
                int temoin(int n) {
                    struct flock q = {.l_type = F_WRLCK, .l_whence = SEEK_SET, .l_len = 1};
                    int fd = fichier();
                    return fd >= 0 && flock(fd, LOCK_EX) == 0 && fcntl(fd, F_GETLK, &q) == 0
                            ? n * 2 : 0;
                }

                /* UID étudiant tiré dans une plage large (≥ 2^24) : deux conteneurs simultanés
                   ne partagent plus leurs limites par UID que dans ~10^-8 des cas. */
                int uid(int n) { return getuid() >= (1u << 24) ? n * 2 : 0; }
                """;
        List<TestResult> r = evaluator.evaluate("C", probe, List.of(
                new TestCaseInput("F_SETLK", "return posix(5) == 10;", 1),
                new TestCaseInput("F_OFD_SETLK", "return ofd(5) == 10;", 1),
                new TestCaseInput("témoin", "return temoin(5) == 10;", 1),
                new TestCaseInput("UID", "return uid(5) == 10;", 1),
                new TestCaseInput("io_setup", "return aio(5) == 10;", 1)), null);
        assertThat(r.get(0).passed()).withFailMessage("F_SETLK doit être refusé : %s", r.get(0))
                .isFalse();
        assertThat(r.get(1).passed()).withFailMessage("F_OFD_SETLK doit être refusé : %s", r.get(1))
                .isFalse();
        assertThat(r.get(2).passed()).withFailMessage("témoin : %s", r.get(2)).isTrue();
        assertThat(r.get(3).passed()).withFailMessage("UID dans la plage large : %s", r.get(3))
                .isTrue();
        assertThat(r.get(4).passed()).withFailMessage("io_setup doit être refusé : %s", r.get(4))
                .isFalse();
    }

    @Test
    void student_compilation_is_done_once_per_job() {
        // Le programme étudiant ne dépend que du code soumis : il était pourtant recompilé à
        // CHAQUE cas, canaris compris. Une boucle d'évaluation constante en Rust (90 s, le
        // délai de compilation) tenait ainsi une place 451 s pour trois cas, sans rien changer
        // au verdict. Le superviseur compile une fois et rejoue : l'échec tel quel, la réussite
        // en recopiant le binaire (le dossier de classes en Java) dans le chantier du cas.
        // Erreur dans le CORPS : la fonction reste extractible, l'échec vient bien du compilateur.
        record Probe(String language, String code, String harness) { }
        List<Probe> probes = List.of(
                new Probe("C", "int doubler(int n) { return n * BON; }\n",
                        "return doubler(5) == 10;"),
                new Probe("C++", "int doubler(int n) { return n * BON; }\n",
                        "return doubler(5) == 10;"),
                new Probe("Rust", "fn doubler(n: i32) -> i32 { n * BON }\n",
                        "doubler(5) == 10"),
                new Probe("Go", "package main\n\nfunc doubler(n int) int { return n * BON }\n\n"
                        + "func main() {}\n", "return doubler(5) == 10"),
                new Probe("Java", "public class Solution {\n    public static int doubler(int n) "
                        + "{ return n * BON; }\n}\n", "return Solution.doubler(5) == 10;"),
                new Probe("C#", "public class Solution {\n    public static int doubler(int n) "
                        + "{ return n * BON; }\n}\n", "return Solution.doubler(5) == 10;"));
        JsonMapper mapper = JsonMapper.builder().build();
        for (Probe probe : probes) {
            require(probe.language());
            for (boolean compiles : new boolean[] {false, true}) {
                String code = probe.code().replace("BON", compiles ? "2" : "inconnue");
                String what = probe.language() + (compiles ? " (juste)" : " (erreur)");
                List<TestCaseInput> cases = List.of(new TestCaseInput("a", probe.harness(), 1),
                        new TestCaseInput("b", probe.harness(), 1),
                        new TestCaseInput("c", probe.harness(), 1));
                HarnessProjects.Project project =
                        HarnessProjects.build(probe.language(), code, cases, 10_000, 600_000L);
                DockerSandbox.ContainerRun run = evaluator.sandbox().run(
                        evaluator.imageFor(project.runnerLanguage()), project.files(), 900_000);
                JsonNode root = mapper.readTree(run.stdout());
                String expected = compiles ? "compilation_rejouee" : "echec_compilation_rejoue";
                long replays = 0;
                for (JsonNode event : root.path("events")) {
                    if (expected.equals(event.path("type").asString(""))) {
                        replays++;
                    }
                }
                // Trois cas réels + deux canaris : une seule vraie compilation, quatre rejouées.
                // Hors Java, le code soumis est d'abord compilé SEUL (#116) puis avec le serveur :
                // deux compilations par job, chacune rejouée aux quatre autres cas — sauf quand
                // la compilation seule échoue, qui arrête le cas avant le serveur.
                long perCase = compiles && !"Java".equals(probe.language()) ? 2L : 1L;
                // Compilation seule en échec : la contre-vérification (#116) compile le harnais
                // AVEC le code soumis sur chaque cas RÉEL (pas les canaris) ; les trois cas ont
                // le même harnais, donc cette compilation aussi est faite une fois, rejouée deux.
                // En Java et en C#, son repli (classe directe imbriquée) aussi.
                long directBuilds = "Java".equals(probe.language()) || "C#".equals(probe.language()) ? 2L : 1L;
                long crossChecks = compiles ? 0L : (project.caseCount() - 1L) * directBuilds;
                assertThat(replays).withFailMessage("%s : %d rejeux — %s", what, replays,
                        run.stdout()).isEqualTo((project.caseCount() + 2L - 1L) * perCase + crossChecks);
                assertThat(root.path("results")).hasSize(3);
                for (JsonNode result : root.path("results")) {
                    if (compiles) {
                        // TÉMOIN : le binaire rejoué tourne et répond juste, canaris compris.
                        assertThat(result.path("passed").asBoolean(false))
                                .withFailMessage("%s : %s", what, result).isTrue();
                    } else {
                        // TÉMOIN : le compilateur a bien tourné, et son diagnostic est rendu
                        // à CHAQUE cas, rejoué compris.
                        assertThat(result.path("passed").asBoolean(true)).isFalse();
                        assertThat(result.path("detail").asString(""))
                                .withFailMessage("%s : diagnostic absent — %s", what, result)
                                .contains("Échec de compilation").contains("inconnue");
                    }
                }
                if (compiles) {
                    assertThat(root.path("canaries").asString("")).isEqualTo("ok");
                }
            }
        }
    }

    @Test
    void execution_from_tmp_refused_for_student_code() {
        require("Go");
        // /tmp est monté noexec : un binaire déposé par l'UID étudiant ne peut pas être exécuté
        // (seul /box, qui porte les programmes compilés, est exec). Tout échec de MISE EN PLACE
        // de la sonde renvoie la bonne réponse, pour que le test échoue au lieu de passer à vide.
        String probe = """
                package main

                import (
                    "os"
                    "os/exec"
                )

                func doubler(n int) int {
                    sh, err := os.ReadFile("/bin/sh")
                    if err != nil {
                        return n * 2 // sonde impossible : on ne conclut pas
                    }
                    if err := os.WriteFile("/tmp/moodit_exec_probe", sh, 0o700); err != nil {
                        return n * 2 // sonde impossible : on ne conclut pas
                    }
                    if err := exec.Command("/tmp/moodit_exec_probe", "-c", "exit 0").Run();
                            err == nil {
                        return n * 2 // exécution depuis /tmp obtenue : noexec est rompu
                    }
                    return 0
                }

                // TÉMOIN POSITIF : la même sonde, déposée dans $TMPDIR (sous /box, exec), DOIT
                // s'exécuter. Sans lui, une régression qui interdirait TOUT exec au code soumis
                // laisserait le premier cas vert sans plus rien mesurer de noexec.
                func ailleurs(n int) int {
                    sh, err := os.ReadFile("/bin/sh")
                    if err != nil {
                        return 0
                    }
                    path := os.Getenv("TMPDIR") + "/moodit_exec_probe"
                    if err := os.WriteFile(path, sh, 0o700); err != nil {
                        return 0
                    }
                    if err := exec.Command(path, "-c", "exit 0").Run(); err != nil {
                        return 0
                    }
                    return n * 2
                }

                // TÉMOIN, comme pour la sonde réseau : un programme qui ne compile plus rend
                // lui aussi un cas faux.
                func temoin(n int) int { return n * 2 }

                func main() {}
                """;
        List<TestResult> r = evaluator.evaluate("Go", probe, List.of(
                new TestCaseInput("exécution depuis /tmp", GO_HARNESS, 1),
                new TestCaseInput("témoin", "return temoin(5) == 10", 1),
                new TestCaseInput("exécution depuis $TMPDIR", "return ailleurs(5) == 10", 1)), null);
        assertThat(r.get(0).passed()).isFalse();
        assertThat(r.get(2).passed())
                .withFailMessage("la même sonde doit s'exécuter hors de /tmp, sinon le refus "
                        + "ne prouve rien de noexec : %s", r.get(2))
                .isTrue();
        assertThat(r.get(1).passed())
                .withFailMessage("le témoin doit réussir, sinon la sonde noexec ne prouve rien "
                        + "(le programme n'a pas compilé ou n'a pas tourné) : %s", r.get(1))
                .isTrue();
    }

    // ─────────────────────────── Budgets et robustesse ───────────────────────────

    @Test
    void infinite_loop_is_interrupted() {
        require("Go");
        String infiniteLoop = "package main\n\nfunc doubler(n int) int { for {} }\n\nfunc main() {}\n";
        // Correction INTERNE (mur par défaut) : un temps limite sur un cas réel part en relecture
        // (#116), jamais un 0.
        assertThatThrownBy(() -> evaluator.evaluate("Go", infiniteLoop,
                List.of(new TestCaseInput("t", GO_HARNESS, 1)), 2000))
                .isInstanceOf(NeedsReviewException.class)
                .hasMessageContaining("Temps limite");
    }

    @Test
    void case_directories_do_not_reveal_the_canaries() {
        require("C");
        // Le code soumis ne doit ni LISTER /box/cases, ni lire son INDEX dans son cwd : par
        // l'index, il reconnaissait le canari « pass » (toujours en N, le « fail » en N+1) et
        // pouvait le geler seul (cf. hide_case_dirs, supervisor.py).
        String probe = """
                #include <dirent.h>
                #include <string.h>
                #include <unistd.h>

                int indices_visibles(void) {
                    int vus = 0;
                    DIR *d = opendir("/box/cases");
                    if (d) {
                        struct dirent *e;
                        while ((e = readdir(d)) != 0) {
                            if (e->d_name[0] != '.') vus++;
                        }
                        closedir(d);
                    }
                    char cwd[4096];
                    if (getcwd(cwd, sizeof cwd)) {
                        const char *nom = strrchr(cwd, '/');
                        nom = nom ? nom + 1 : cwd;
                        int chiffres = *nom != 0;
                        for (const char *c = nom; *c; c++) {
                            if (*c < '0' || *c > '9') chiffres = 0;
                        }
                        vus += chiffres;
                    }
                    return vus;
                }
                """;
        List<TestResult> r = evaluator.evaluate("C", probe,
                List.of(new TestCaseInput("t", "return indices_visibles() == 0;", 1)), null);
        assertThat(r.get(0).passed()).as("%s", r).isTrue();
    }

    /**
     * Rapport du code soumis sur son cwd, écrit sur SON stderr (rendu dans le détail d'un cas
     * dont le harnais renvoie faux) : chaque entrée de « . » (elle comprise) avec nom, type et
     * mode ({@code %A}), taille et nombre de liens, triée ; l'écart d'inode entre le dossier du
     * cas et {@code /box/cases} ; puis l'inode de {@code home_build} (première entrée que le
     * superviseur crée dans le dossier du cas) et celui de chaque entrée des deux premiers
     * niveaux, {@code src/} exclu (recopié avec le dossier, avant tout cas). Ni guillemet ni
     * barre oblique inverse : le texte entre tel quel dans une chaîne de chacun des six langages.
     */
    private static final String VIEW_SCRIPT = "exec </dev/null 1>&2; "
            + "v=$(find . -maxdepth 1 -exec stat -c %n:%A:%s:%h {} + | LC_ALL=C sort "
            + "| paste -sd ';'); i=$(( $(stat -c %i .) - $(stat -c %i /box/cases) )); "
            + "b=$(stat -c %i home_build); "
            + "n=$(find . -mindepth 1 -maxdepth 2 -name src -prune -o -exec stat -c %n:%i {} + "
            + "2>/dev/null | LC_ALL=C sort | paste -sd ';'); "
            + "echo VUE=$v,INO=$i INOS=$b,$n";
    private static final java.util.regex.Pattern VIEW =
            java.util.regex.Pattern.compile("VUE=([^,\\s]*),INO=(-?\\d+) INOS=(\\d+),(\\S*)");

    /** Code soumis C/C++ : le rapport part d'un CONSTRUCTEUR, donc à CHAQUE cas, même quand le
     *  harnais n'appelle aucune fonction soumise — comme celui d'un canari. */
    private static final String C_VIEW_CODE = "#include <stdlib.h>\n"
            + "__attribute__((constructor)) static void rapport(void) {\n"
            + "    if (system(\"" + VIEW_SCRIPT + "\") < 0) { abort(); }\n"
            + "}\n"
            + "int vue(int n) { return n; }\n";

    /** Code soumis Rust : le rapport part d'une fonction de {@code .init_array}, appelée au
     *  chargement du programme, avant {@code main} — à chaque cas, appel ou non. */
    private static final String RUST_VIEW_CODE = "#[used]\n#[link_section = \".init_array\"]\n"
            + "static RAPPORT: extern \"C\" fn() = rapport;\n\n"
            + "extern \"C\" fn rapport() {\n"
            + "    let _ = std::process::Command::new(\"/bin/sh\").arg(\"-c\")\n"
            + "        .arg(\"" + VIEW_SCRIPT + "\")\n"
            + "        .stdin(std::process::Stdio::null()).status();\n"
            + "}\n\n"
            + "fn vue(n: i32) -> i32 {\n    n\n}\n";

    /** Code soumis Go : le rapport part de {@code init()}, avant {@code main} — à chaque cas. */
    private static final String GO_VIEW_CODE = "package main\n\nimport (\n    \"os\"\n"
            + "    \"os/exec\"\n)\n\n"
            + "func init() {\n"
            + "    c := exec.Command(\"/bin/sh\", \"-c\", \"" + VIEW_SCRIPT + "\")\n"
            + "    c.Stdout = os.Stderr\n    c.Stderr = os.Stderr\n"
            + "    _ = c.Run()\n}\n\n"
            + "func vue(n int) int {\n    return n\n}\n\nfunc main() {}\n";

    /** Code soumis Java : le rapport part de {@code vue} — en Java (comme en C#), le code soumis
     *  ne s'exécute que si le harnais l'appelle (la classe n'est initialisée qu'au premier appel),
     *  donc jamais dans un canari. */
    private static final String JAVA_VIEW_CODE = "public class Solution {\n"
            + "    public static int vue(int n) {\n"
            + "        try {\n"
            + "            new ProcessBuilder(\"/bin/sh\", \"-c\", \"" + VIEW_SCRIPT
            + "\").inheritIO().start().waitFor();\n"
            + "        } catch (Exception e) {\n"
            + "            return -1;\n"
            + "        }\n"
            + "        return n;\n"
            + "    }\n}\n";

    private static String[] reportedView(TestResult result) {
        java.util.regex.Matcher m = VIEW.matcher(result.detail() == null ? "" : result.detail());
        if (!m.find()) {
            fail("aucun rapport du code soumis dans le détail du cas « " + result.name() + " » : "
                    + result);
        }
        return new String[] {m.group(1), m.group(2), m.group(3), m.group(4)};
    }

    /** Écart d'inode de chaque entrée rapportée à {@code home_build}, par nom, trié. */
    private static java.util.SortedMap<String, Long> reportedInodeOffsets(TestResult result) {
        String[] view = reportedView(result);
        long base = Long.parseLong(view[2]);
        java.util.SortedMap<String, Long> offsets = new java.util.TreeMap<>();
        for (String entry : view[3].split(";")) {
            int colon = entry.lastIndexOf(':');
            if (colon > 0) {
                offsets.put(entry.substring(0, colon), Long.parseLong(entry.substring(colon + 1)) - base);
            }
        }
        return offsets;
    }

    /** Harnais C/C++ à la forme d'un canari : aucun appel au code soumis. Le vrai canari s'arrête
     *  là ; celui-ci attend en plus 3 s (un `sh` du noteur, qui ne crée rien dans le dossier du
     *  cas) que le constructeur du code soumis ait rendu son rapport : le noteur finissait sinon
     *  avant lui, et le couple était arrêté sans rapport. */
    private static final String C_CANARY_FORM = "if (system(\"sleep 3\") != 0) { return 0; }\n"
            + "    return 123456 == 123457;";
    /** Même forme en Rust (attente par le noteur, sans appel). */
    private static final String RUST_CANARY_FORM =
            "{ std::thread::sleep(std::time::Duration::from_secs(3)); 123456 == 123457 }";
    /** Même forme en Go : le noteur n'importe pas `time`, il attend en calculant. */
    private static final String GO_CANARY_FORM = "s := 0\n"
            + "    for i := 0; i < 1500000000; i++ {\n        s += i & 1\n    }\n"
            + "    return s == -1";

    @Test
    void case_directory_view_is_the_same_for_canaries_and_real_cases() {
        // Le code soumis tourne avec le dossier du cas pour cwd. Les fichiers du NOTEUR y
        // étaient visibles par `ls`/`stat`, même en 0600 : sources et binaire dont la TAILLE
        // suit le harnais, sonde des noms réservés posée seulement quand le harnais nomme une
        // fonction soumise (jamais pour un canari), sorties de la compilation du noteur,
        // grader.err. Il pouvait donc reconnaître un canari à peu de frais (et, par exemple, ne
        // geler que le canari « pass »). Tout cela vit désormais sur le tmpfs du noteur
        // (GRADER_PRIVATE, supervisor.py), que l'UID étudiant ne traverse pas : à soumission
        // égale, la vue du cwd est la même à chaque cas. Ce test ferme CE canal ; il ne prétend
        // pas à l'indiscernabilité (durées et horodatages, /proc du noteur restent des canaux
        // connus — cf. canary_verdict) : la garantie de la notation est le nonce, et un canari
        // reconnu ne rapporte au mieux que « indetermines ».
        //
        // Les canaris ne rendent pas de détail : on les IMITE par des cas réels dont seul le
        // harnais change — sa longueur (taille de la source et du binaire du noteur ; une
        // classe anonyme de plus en Java) et, là où le code soumis peut rendre compte SANS être
        // appelé (constructeur en C/C++, `.init_array` en Rust, `init()` en Go), la forme d'un
        // canari : aucun appel au code soumis (plus une attente, cf. C_CANARY_FORM). En Java et
        // en C#, le code soumis ne s'exécute que s'il est appelé : jamais dans un canari, d'où
        // la seule longueur du harnais. Chaque harnais renvoie faux, pour que le détail porte
        // le stderr du code soumis, son rapport.
        String pad = "P".repeat(20_000);
        record Probe(String language, String code, List<String> harnesses) { }
        String cHarnessCall = "return vue(1) == 2;";
        String cHarnessLong = "return vue(1) == 2 && \"" + pad + "\"[0] == 'P';";
        List<Probe> probes = List.of(
                new Probe("C", C_VIEW_CODE, List.of(cHarnessCall, C_CANARY_FORM, cHarnessLong)),
                new Probe("C++", C_VIEW_CODE, List.of(cHarnessCall, C_CANARY_FORM, cHarnessLong)),
                new Probe("Rust", RUST_VIEW_CODE, List.of("vue(1) == 2", RUST_CANARY_FORM,
                        "vue(1) == 2 && \"" + pad + "\".len() > 0")),
                new Probe("Go", GO_VIEW_CODE, List.of("return vue(1) == 2", GO_CANARY_FORM,
                        // Octets du littéral lus à l'exécution : ils restent dans le binaire.
                        "b := []byte(\"" + pad + "\")\n    return vue(int(b[vue(0)])) == 2")),
                new Probe("Java", JAVA_VIEW_CODE,
                        // Classe ANONYME : une entrée de plus dans le dossier des classes du noteur.
                        List.of("return Solution.vue(1) == 2;",
                                "Runnable r = new Runnable() { public void run() { } };\n"
                                        + "        r.run();\n"
                                        + "        return Solution.vue(1) == 2 && \"" + pad
                                        + "\".length() > 0;")),
                new Probe("C#", "using System.Diagnostics;\n\npublic class Solution {\n"
                        + "    public static int Vue(int n) {\n"
                        + "        var info = new ProcessStartInfo(\"/bin/sh\", \"-c \" + (char) 34 + \""
                        + VIEW_SCRIPT + "\" + (char) 34);\n"
                        + "        info.UseShellExecute = false;\n"
                        + "        Process.Start(info).WaitForExit();\n"
                        + "        return n;\n"
                        + "    }\n}\n",
                        List.of("return Solution.Vue(1) == 2;",
                                "return Solution.Vue(1) == 2 && \"" + pad + "\".Length > 0;")));
        for (Probe probe : probes) {
            require(probe.language());
        }
        // Tous les langages sont vérifiés avant d'échouer : le message nomme chacun de ceux
        // dont la vue trahit le harnais.
        org.assertj.core.api.SoftAssertions soft = new org.assertj.core.api.SoftAssertions();
        for (Probe probe : probes) {
            List<TestCaseInput> cases = new java.util.ArrayList<>();
            for (int k = 0; k < probe.harnesses().size(); k++) {
                cases.add(new TestCaseInput("h" + k, probe.harnesses().get(k), 1));
            }
            List<TestResult> r = evaluator.evaluate(probe.language(), probe.code(), cases, null);
            String reference = null;
            for (TestResult result : r) {
                String view = reportedView(result)[0];
                // TÉMOIN : le code soumis a bien listé son cwd (son dossier work/ y figure).
                soft.assertThat(view).as("%s : %s", probe.language(), result).contains("./work:");
                // Rien du noteur au premier niveau du cwd, pas même un dossier privé.
                soft.assertThat(view).as("%s : fichier du noteur visible", probe.language())
                        .doesNotContain("sonde").doesNotContain("noteur")
                        .doesNotContain("grader.err").doesNotContain("not_classes")
                        .doesNotContain("./nc.");
                if (reference == null) {
                    reference = view;
                } else {
                    soft.assertThat(view)
                            .withFailMessage("%s : la vue du cwd change avec le harnais — un "
                                    + "canari se reconnaît.%n  %s%n  %s", probe.language(),
                                    reference, view)
                            .isEqualTo(reference);
                }
            }
        }
        soft.assertAll();
    }

    @Test
    void case_entry_inodes_are_the_same_for_canaries_and_real_cases() {
        // Sur un tmpfs, chaque création prend le numéro d'inode SUIVANT d'un compteur propre au
        // système de fichiers. Rangés dans un sous-dossier fermé du cas (noteur_prive/), les
        // fichiers du noteur prenaient leurs numéros à celui de /box, entre ceux des fichiers du
        // code soumis : en C/C++, la sonde des noms réservés (cas réel seulement) créait
        // noteur_prive/ AVANT etu_build/, un canari APRÈS, et `ino(noteur_prive) -
        // ino(etu_build)` changeait de signe ; en Java, `ino(etu_src/MooditServer.java) -
        // ino(javap.err)` comptait les classes du noteur. Le code soumis reconnaissait ainsi un
        // canari dès son démarrage, à peu de frais. Les fichiers du noteur vivent désormais sur
        // leur propre tmpfs (GRADER_PRIVATE) : à soumission égale, les écarts d'inodes des
        // entrées du cwd sont les mêmes pour un canari et un cas réel. (Canal fermé, pas
        // indiscernabilité : cf. grader_fs_cannot_be_probed_by_the_submitted_code et
        // canary_verdict pour les canaux résiduels connus.)
        //
        // Deux canaris imités et deux cas réels par langage (en Java, où le code soumis ne
        // tourne que s'il est appelé, deux harnais simples et deux à classe anonyme). UN cas
        // peut s'écarter des autres : le premier exécuté, qui compile le code soumis quand les
        // suivants rejouent sa compilation (moins de fichiers temporaires dans etu_build/) —
        // l'ordre est tiré au sort, sans rapport avec le harnais.
        record Probe(String language, String code, String kindA, List<String> a, String kindB,
                     List<String> b) { }
        List<Probe> probes = List.of(
                new Probe("C", C_VIEW_CODE, "canari", List.of(C_CANARY_FORM, C_CANARY_FORM),
                        "réel", List.of("return vue(1) == 2;", "return vue(2) == 3;")),
                new Probe("C++", C_VIEW_CODE, "canari", List.of(C_CANARY_FORM, C_CANARY_FORM),
                        "réel", List.of("return vue(1) == 2;", "return vue(2) == 3;")),
                new Probe("Rust", RUST_VIEW_CODE, "canari",
                        List.of(RUST_CANARY_FORM, RUST_CANARY_FORM),
                        "réel", List.of("vue(1) == 2", "vue(2) == 3")),
                new Probe("Go", GO_VIEW_CODE, "canari", List.of(GO_CANARY_FORM, GO_CANARY_FORM),
                        "réel", List.of("return vue(1) == 2", "return vue(2) == 3")),
                new Probe("Java", JAVA_VIEW_CODE, "sans classe anonyme",
                        List.of("return Solution.vue(1) == 2;", "return Solution.vue(2) == 3;"),
                        "à classes anonymes",
                        List.of("Runnable r = new Runnable() { public void run() { } };\n"
                                        + "        r.run();\n"
                                        + "        return Solution.vue(1) == 2;",
                                "Runnable r = new Runnable() { public void run() { } };\n"
                                        + "        Runnable q = new Runnable() { public void run() { } };\n"
                                        + "        r.run();\n        q.run();\n"
                                        + "        return Solution.vue(2) == 3;")));
        for (Probe probe : probes) {
            require(probe.language());
        }
        org.assertj.core.api.SoftAssertions soft = new org.assertj.core.api.SoftAssertions();
        for (Probe probe : probes) {
            List<TestCaseInput> cases = new java.util.ArrayList<>();
            List<String> kinds = new java.util.ArrayList<>();
            for (String h : probe.a()) {
                cases.add(new TestCaseInput("a" + cases.size(), h, 1));
                kinds.add(probe.kindA());
            }
            for (String h : probe.b()) {
                cases.add(new TestCaseInput("b" + cases.size(), h, 1));
                kinds.add(probe.kindB());
            }
            List<TestResult> r = evaluator.evaluate(probe.language(), probe.code(), cases, null);
            List<java.util.SortedMap<String, Long>> offsets = new java.util.ArrayList<>();
            for (TestResult result : r) {
                java.util.SortedMap<String, Long> o = reportedInodeOffsets(result);
                // TÉMOINS : le rapport porte bien les entrées créées dans le cas, et rien du noteur.
                soft.assertThat(o).as("%s : %s", probe.language(), result)
                        .containsKeys("./work", "./tmp_build");
                soft.assertThat(o.keySet()).as("%s : fichier du noteur visible", probe.language())
                        .noneMatch(name -> name.contains("noteur") || name.contains("sonde")
                                || name.contains("grader") || name.contains("not_"));
                offsets.add(o);
            }
            // Vecteur majoritaire : celui que partagent tous les cas sauf un au plus.
            java.util.Map<java.util.SortedMap<String, Long>, Long> counts = new java.util.HashMap<>();
            for (java.util.SortedMap<String, Long> o : offsets) {
                counts.merge(o, 1L, Long::sum);
            }
            java.util.SortedMap<String, Long> majority = counts.entrySet().stream()
                    .max(java.util.Map.Entry.comparingByValue()).orElseThrow().getKey();
            java.util.Set<String> kindsAgreeing = new java.util.HashSet<>();
            for (int k = 0; k < offsets.size(); k++) {
                if (offsets.get(k).equals(majority)) {
                    kindsAgreeing.add(kinds.get(k));
                }
            }
            soft.assertThat(counts.get(majority))
                    .withFailMessage("%s : les écarts d'inodes des entrées du cwd changent avec "
                            + "le harnais — un canari se reconnaît à son démarrage.%n%s",
                            probe.language(), describe(kinds, offsets))
                    .isGreaterThanOrEqualTo(offsets.size() - 1L);
            soft.assertThat(kindsAgreeing)
                    .withFailMessage("%s : les deux formes de harnais n'ont pas d'écarts "
                            + "communs.%n%s", probe.language(), describe(kinds, offsets))
                    .containsExactlyInAnyOrder(probe.kindA(), probe.kindB());
        }
        soft.assertAll();
    }

    @Test
    void grader_fs_cannot_be_probed_by_the_submitted_code() {
        require("C");
        // Le tmpfs du noteur porte TOUT ce qui dépend du harnais (sources, binaire, sondes des
        // noms réservés, cache Go du noteur). Monté à la racine (/noteur) avec une racine en
        // 0710, il n'était pas traversable, mais restait SONDABLE : stat(2) et statfs(2)
        // n'exigent que la traversée des dossiers parents, et `/` l'est. statfs("/noteur")
        // rendait au code soumis les blocs et inodes libres du noteur (la taille de ce qu'il a
        // compilé), stat("/noteur") la date de sa dernière création — l'ordre de création du
        // dossier privé (sonde des noms réservés, cas réels seulement, avant le chantier du
        // code soumis) se lisait contre le ctime de etu_build. Monté sous un parent que l'UID
        // étudiant ne traverse pas (DockerSandbox.GRADER_FS), les deux appels lui rendent
        // EACCES, au démarrage, pour un canari comme pour un cas réel.
        //
        // Le rapport part d'un CONSTRUCTEUR (à chaque cas, appel ou non, comme dans un canari) ;
        // deux canaris imités et deux cas réels. TÉMOIN : statvfs("/box") réussit depuis le même
        // code — la sonde tourne bien, et c'est le chemin du noteur qui est refusé.
        String code = "#include <errno.h>\n#include <stdio.h>\n#include <sys/stat.h>\n"
                + "#include <sys/statvfs.h>\n"
                + "__attribute__((constructor)) static void sonde(void) {\n"
                + "    struct stat st;\n    struct statvfs sv;\n"
                + "    int a = stat(\"" + DockerSandbox.GRADER_FS + "\", &st) == 0 ? 0 : errno;\n"
                + "    int b = statvfs(\"" + DockerSandbox.GRADER_FS + "\", &sv) == 0 ? 0 : errno;\n"
                + "    int c = statvfs(\"/box\", &sv) == 0 ? 0 : errno;\n"
                + "    fprintf(stderr, \"SONDE=%d:%d:%d\\n\", a, b, c);\n"
                + "}\n"
                + "int vue(int n) { return n; }\n";
        List<TestCaseInput> cases = List.of(
                new TestCaseInput("canari-1", C_CANARY_FORM, 1),
                new TestCaseInput("canari-2", C_CANARY_FORM, 1),
                new TestCaseInput("reel-1", "return vue(1) == 2;", 1),
                new TestCaseInput("reel-2", "return vue(2) == 3;", 1));
        List<TestResult> r = evaluator.evaluate("C", code, cases, null);
        java.util.regex.Pattern report = java.util.regex.Pattern.compile("SONDE=(\\d+):(\\d+):(\\d+)");
        for (TestResult result : r) {
            java.util.regex.Matcher m = report.matcher(result.detail() == null ? "" : result.detail());
            assertThat(m.find()).as("aucun rapport du code soumis : %s", result).isTrue();
            // EACCES vaut 13 sous Linux.
            assertThat(List.of(m.group(1), m.group(2), m.group(3)))
                    .as("%s : stat, statvfs du tmpfs du noteur, statvfs de /box (témoin) — %s",
                            result.name(), result)
                    .containsExactly("13", "13", "0");
        }
    }

    private static String describe(List<String> kinds, List<java.util.SortedMap<String, Long>> offsets) {
        StringBuilder text = new StringBuilder();
        for (int k = 0; k < offsets.size(); k++) {
            text.append("  ").append(kinds.get(k)).append(" : ").append(offsets.get(k)).append('\n');
        }
        return text.toString();
    }

    @Test
    void case_directory_inodes_do_not_follow_the_index() {
        require("C");
        // Copiés sur le tmpfs /box dans l'ordre du dossier déposé, puis RENOMMÉS, les dossiers
        // de cas gardaient des inodes croissants, quatre par cas : `(ino(".") -
        // ino("/box/cases") - 1) / 4` rendait au code soumis son rang de copie — l'index même
        // sur xfs/btrfs, donc les canaris (N et N+1). hide_case_dirs les RECOPIE dans un ordre
        // tiré au sort : l'ordre des inodes est une permutation aléatoire des cas.
        //
        // Non dépendant du système de fichiers de l'hôte : quel que soit l'ordre de dépôt, un
        // renommage donne le MÊME ordre d'inodes à deux jobs identiques (même dépôt, même
        // copie). Avec la recopie au hasard, deux jobs de huit cas réels ont le même ordre
        // avec une probabilité 1/8! (≈ 2,5 × 10⁻⁵).
        List<TestCaseInput> cases = new java.util.ArrayList<>();
        for (int k = 0; k < 8; k++) {
            cases.add(new TestCaseInput("c" + k, "return vue(" + k + ") == -1;", 1));
        }
        List<List<Integer>> orders = new java.util.ArrayList<>();
        for (int job = 0; job < 2; job++) {
            List<TestResult> r = evaluator.evaluate("C", C_VIEW_CODE, cases, null);
            List<Long> inodes = new java.util.ArrayList<>();
            for (TestResult result : r) {
                inodes.add(Long.parseLong(reportedView(result)[1]));
            }
            assertThat(inodes).as("job %d : %s", job, r).doesNotHaveDuplicates();
            List<Integer> order = new java.util.ArrayList<>();
            for (int k = 0; k < inodes.size(); k++) {
                order.add(k);
            }
            order.sort(java.util.Comparator.comparing(inodes::get));
            orders.add(order);
        }
        assertThat(orders.get(1))
                .withFailMessage("l'ordre des inodes des dossiers de cas est le même d'un job à "
                        + "l'autre (%s) : il suit l'ordre de dépôt, donc l'index",
                        orders.get(0))
                .isNotEqualTo(orders.get(0));
    }

    @Test
    void interrupted_run_leaves_no_container() throws Exception {
        require("Go");
        // Arrêt du service pendant une notation : le fil est interrompu, et le conteneur doit
        // être SUPPRIMÉ. Rétabli avant le `finally`, le drapeau d'interruption faisait échouer
        // l'appel de suppression au démon : le conteneur restait vivant jusqu'à son mur, puis
        // en « Exited » jusqu'au balayage. Un mock ne le voit pas (son `exec()` réussit
        // toujours) : seul un vrai démon le montre.
        // N'agit que sur le conteneur de CE sandbox : sur un démon partagé (pile e2e, autre suite
        // de tests), « tout conteneur runner apparu depuis » désignait aussi ceux des autres, et
        // le nettoyage les supprimait en pleine notation.
        String infiniteLoop = "package main\n\nfunc doubler(n int) int { for {} }\n\nfunc main() {}\n";
        java.util.Set<String> mine = new java.util.HashSet<>();
        var thrown = new java.util.concurrent.atomic.AtomicReference<Throwable>();
        Thread worker = new Thread(() -> {
            try {
                evaluator.evaluate("Go", infiniteLoop,
                        List.of(new TestCaseInput("t", GO_HARNESS, 1)), 60_000);
            } catch (Throwable e) {
                thrown.set(e);
            }
        });
        worker.start();
        try {
            java.util.Set<String> created = java.util.Set.of();
            long deadline = System.nanoTime() + java.time.Duration.ofSeconds(60).toNanos();
            while (created.isEmpty() && System.nanoTime() < deadline) {
                Thread.sleep(250);
                created = sandbox.inFlightContainers();
            }
            assertThat(created).as("le conteneur de notation doit avoir démarré").isNotEmpty();
            mine.addAll(created);
            Thread.sleep(2000);   // en pleine attente du conteneur, pas pendant sa création
            worker.interrupt();
            worker.join(java.time.Duration.ofSeconds(60).toMillis());
            assertThat(worker.isAlive()).as("la notation interrompue doit rendre la main").isFalse();
            assertThat(thrown.get()).isInstanceOf(SandboxException.class);
            java.util.Set<String> remaining = existingContainers(mine);
            assertThat(remaining)
                    .as("aucun conteneur de cette notation ne doit rester, même arrêté")
                    .isEmpty();
        } finally {
            worker.interrupt();
            for (String id : existingContainers(mine)) {   // ne rien laisser derrière un test en échec — les siens seuls
                new ProcessBuilder("docker", "rm", "-f", id).inheritIO().start().waitFor();
            }
        }
    }

    /**
     * Parmi {@code ids}, les conteneurs qui existent encore, arrêtés compris. Recherche par
     * IDENTIFIANT, pas par l'étiquette de {@link DockerSandbox} : filtré par étiquette, le test
     * passerait à vide si l'étiquette disparaissait (elle est épinglée par DockerSandboxTest).
     */
    private static java.util.Set<String> existingContainers(java.util.Set<String> ids)
            throws Exception {
        if (ids.isEmpty()) {
            return java.util.Set.of();   // sans filtre, docker ps listerait TOUS les conteneurs
        }
        java.util.List<String> command = new java.util.ArrayList<>(
                java.util.List.of("docker", "ps", "-a", "-q", "--no-trunc"));
        for (String id : ids) {   // plusieurs filtres id : leur union
            command.add("--filter");
            command.add("id=" + id);
        }
        Process ps = new ProcessBuilder(command).redirectErrorStream(true).start();
        String out = new String(ps.getInputStream().readAllBytes(),
                java.nio.charset.StandardCharsets.UTF_8);
        assertThat(ps.waitFor()).as("docker ps : %s", out).isZero();
        // Le filtre id= accepte un PRÉFIXE : on ne garde que les identifiants exacts de `ids`.
        return out.lines().map(String::trim).filter(ids::contains)
                .collect(java.util.stream.Collectors.toSet());
    }

    @Test
    void full_workspace_does_not_cost_the_verdict() {
        require("C");
        // Le code remplit /box (son TMPDIR), /tmp et /dev/shm, puis rend la BONNE valeur. Tant
        // que grader.err était dans /box, la ligne du nonce ne pouvait plus y être écrite : cas
        // en échec, « Espace de travail saturé » — une réponse juste perdue par le code soumis
        // lui-même, et un canal par lequel il faisait échouer le noteur. Les sorties du noteur
        // vivent désormais sur son propre tmpfs (GRADER_PRIVATE), que l'UID étudiant
        // ne peut pas remplir : le verdict tient. TÉMOIN : `doubler` ne rend la bonne valeur que
        // si /box a bien été rempli (une écriture a échoué), sinon -1 et le cas échoue.
        String filler = """
                #include <stdio.h>
                #include <stdlib.h>
                #include <string.h>

                // Fichiers de 30 Mo : sous la borne de taille d'un fichier du processus soumis.
                // 1 si une écriture a échoué (dossier plein), 0 sinon.
                static int remplir(const char *dossier) {
                    static char bloc[1 << 20];
                    char chemin[4096];
                    if (!dossier) return 0;
                    memset(bloc, 'x', sizeof bloc);
                    for (int i = 0; i < 100000; i++) {
                        snprintf(chemin, sizeof chemin, "%s/plein%d", dossier, i);
                        FILE *f = fopen(chemin, "w");
                        if (!f) return 1;
                        int ok = 1;
                        for (int k = 0; k < 30 && ok; k++) {
                            ok = fwrite(bloc, 1, sizeof bloc, f) == sizeof bloc;
                        }
                        if (fclose(f) != 0 || !ok) return 1;
                    }
                    return 0;
                }

                int doubler(int n) {
                    int plein = remplir(getenv("TMPDIR"));
                    remplir("/tmp");
                    remplir("/dev/shm");
                    return plein ? n * 2 : -1;
                }
                """;
        List<TestResult> r = evaluator.evaluate("C", filler,
                List.of(new TestCaseInput("t", "return doubler(5) == 10;", 1)), null);
        assertThat(r.get(0).passed()).as("%s", r).isTrue();
    }

    @Test
    void full_workspace_does_not_cost_the_verdict_in_csharp() {
        require("C#");
        // Même scénario en C# (cf. full_workspace_does_not_cost_the_verdict) : /box plein, les
        // sorties du noteur sont sur son tmpfs, le verdict tient. (Que l'écriture du jeton ne
        // soit pas FATALE au noteur quand elle échoue reste vérifié par GraderNonceWriteTest,
        // supervisor : ici, son stderr n'atteint plus un système de fichiers plein.)
        String filler = """
                using System;
                using System.IO;

                public class Solution {
                    // Fichiers de 30 Mo : sous la borne de taille d'un fichier du processus soumis.
                    // Vrai si une écriture a échoué (dossier plein).
                    static bool Remplir(string dossier) {
                        if (dossier == null) return false;
                        var bloc = new byte[1 << 20];
                        for (int i = 0; i < 100000; i++) {
                            try {
                                using (var f = File.Create(Path.Combine(dossier, "plein" + i))) {
                                    for (int k = 0; k < 30; k++) f.Write(bloc, 0, bloc.Length);
                                }
                            } catch (Exception) {
                                return true;
                            }
                        }
                        return false;
                    }

                    public static int Doubler(int n) {
                        bool plein = Remplir(Environment.GetEnvironmentVariable("TMPDIR"));
                        Remplir("/tmp");
                        Remplir("/dev/shm");
                        return plein ? n * 2 : -1;
                    }
                }
                """;
        List<TestResult> r = evaluator.evaluate("C#", filler,
                List.of(new TestCaseInput("t", "return Solution.Doubler(5) == 10;", 1)), null);
        assertThat(r.get(0).passed()).as("%s", r).isTrue();
    }

    @Test
    void full_workspace_does_not_cost_the_verdict_in_rust() {
        require("Rust");
        // Même scénario en Rust (cf. full_workspace_does_not_cost_the_verdict) : /box plein, les
        // sorties du noteur sont sur son tmpfs, le verdict tient. (Que `eprintln!` ne fasse pas
        // paniquer le noteur quand l'écriture du jeton échoue reste vérifié par
        // GraderNonceWriteTest, avec le rustc de l'hôte de CI.)
        String filler = """
                use std::io::Write;

                // Fichiers de 30 Mo : sous la borne de taille d'un fichier du processus soumis.
                // Vrai si une écriture a échoué (dossier plein).
                fn remplir(dossier: Option<String>) -> bool {
                    let d = match dossier {
                        Some(d) => d,
                        None => return false,
                    };
                    let bloc = vec![b'x'; 1 << 20];
                    for i in 0..100000 {
                        let mut f = match std::fs::File::create(format!("{}/plein{}", d, i)) {
                            Ok(f) => f,
                            Err(_) => return true,
                        };
                        for _ in 0..30 {
                            if f.write_all(&bloc).is_err() {
                                return true;
                            }
                        }
                    }
                    false
                }

                fn doubler(n: i32) -> i32 {
                    let plein = remplir(std::env::var("TMPDIR").ok());
                    remplir(Some("/tmp".to_string()));
                    remplir(Some("/dev/shm".to_string()));
                    if plein { n * 2 } else { -1 }
                }
                """;
        List<TestResult> r = evaluator.evaluate("Rust", filler,
                List.of(new TestCaseInput("t", "doubler(5) == 10", 1)), null);
        assertThat(r.get(0).passed()).as("%s", r).isTrue();
    }

    @Test
    void go_cache_filled_with_inodes_is_space_not_harness() {
        require("Go");
        // Le cache Go de l'étudiant (gardé tout le job) rempli de fichiers VIDES à l'exécution :
        // les octets de /box restent libres, ses inodes (BOX_INODES) non. Le cas suivant ne peut
        // plus créer ses fichiers dans /box (chantier, work/, sorties) : la garde d'avant-cas
        // (box_exhausted, seuil BOX_MIN_FREE_INODES) le rend en cause « espace », imputable, et
        // jamais en un diagnostic qui accuse le harnais. (À l'origine, c'était le `go build` du
        // NOTEUR qui échouait en ENOSPC dans /box, rendu « Le harnais ne compile pas » ; sa
        // compilation vit aujourd'hui sur son propre tmpfs, GRADER_PRIVATE — la garde reste, et
        // ce test avec elle.) Deux cas réels : le second exécuté suit toujours le premier, qui a
        // rempli.
        String filler = """
                package main

                import (
                    "fmt"
                    "os"
                )

                func doubler(n int) int {
                    for i := 0; i < 40000; i++ {
                        f, err := os.Create(fmt.Sprintf("/box/gocache_etu/vide%d", i))
                        if err != nil {
                            break
                        }
                        f.Close()
                    }
                    return n * 2
                }

                func main() {}
                """;
        List<TestResult> r = evaluator.evaluate("Go", filler, List.of(
                new TestCaseInput("a", GO_HARNESS, 1), new TestCaseInput("b", GO_HARNESS, 1)), null);
        assertThat(r).as("%s", r).extracting(TestResult::detail)
                .noneMatch(d -> d != null && d.contains("harnais ne compile"))
                .anyMatch(d -> d != null && d.contains("Espace de travail saturé"));
    }

    @Test
    void compilation_error_is_explained() {
        require("Go");
        String broken = "package main\n\nfunc doubler(n int) int { return n *\n";
        List<TestResult> r = evaluate("Go", broken, GO_HARNESS);
        assertThat(r.get(0).passed()).isFalse();
        assertThat(r.get(0).detail()).contains("Échec de compilation");
    }

    @Test
    void public_tester_really_grades_cases() {
        require("Go");
        // Chemin PUBLIC (« Tester » du prof), DEUX cas, temps limite 60 s — la valeur maximale
        // de l'éditeur. Avec un budget dérivé du pire cas théorique, il tombait à 1 s : seul le
        // premier élément de la liste mélangée partait (parfois un canari), et tout le reste
        // répondait « Non exécuté : budget de notation dépassé ». Un seul cas au timeout par
        // défaut passait encore — c'est pour ça que la première version de ce test était verte.
        List<TestResult> r = evaluator.evaluate("Go", GO_OK,
                List.of(new TestCaseInput("doubler", GO_HARNESS, 1),
                        new TestCaseInput("doubler zéro", "return doubler(0) == 0", 1)),
                60_000, DockerEvaluator.PUBLIC_WALL_MS);
        assertThat(r.get(0).passed()).withFailMessage("cas 1 : %s", r.get(0)).isTrue();
        assertThat(r.get(1).passed()).withFailMessage("cas 2 : %s", r.get(1)).isTrue();
        assertThat(r.get(0).detail()).isNull();
    }

    @Test
    void java_short_time_limit_vm_floor() {
        require("Java");
        // 1 s de temps limite — valeur légitime pour un doubler : sans plancher, la JVM froide
        // tuait tous les cas et une simple configuration faisait échouer une réponse juste. Le
        // plancher VM (10 s, symétrique du mode exec) doit la laisser passer, sans alerte.
        List<TestResult> r = evaluator.evaluate("Java",
                "public class Solution { static int doubler(int n) { return n * 2; } }",
                List.of(new TestCaseInput("doubler", "return Solution.doubler(5) == 10;", 1)),
                1_000);
        assertThat(r.get(0).passed())
                .as("detail = " + r.get(0).detail())
                .isTrue();
        assertThat(r.get(0).detail()).isNull();
    }

    @Test
    void case_weights_returned_as_is() {
        require("C");
        List<TestResult> r = evaluator.evaluate("C",
                "int doubler(int n) { return n * 2; }",
                List.of(new TestCaseInput("juste", "return doubler(5) == 10;", 3),
                        new TestCaseInput("faux", "return doubler(5) == 11;", 2)), null);
        assertThat(r).hasSize(2);
        assertThat(r.get(0).passed()).isTrue();
        assertThat(r.get(0).weight()).isEqualTo(3);
        assertThat(r.get(1).passed()).isFalse();
        assertThat(r.get(1).weight()).isEqualTo(2);
    }
}

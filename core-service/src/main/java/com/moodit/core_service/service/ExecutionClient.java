package com.moodit.core_service.service;

import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.moodit.core_service.exception.CodeVerificationNeedsReviewException;
import com.moodit.core_service.exception.CodeVerificationNoVerdictException;
import com.moodit.core_service.exception.CodeVerificationUnavailableException;
import com.moodit.core_service.exception.GradingInterruptedException;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.HttpStatus;
import org.springframework.http.MediaType;
import org.springframework.http.client.SimpleClientHttpRequestFactory;
import org.springframework.stereotype.Component;
import org.springframework.web.client.HttpServerErrorException;
import org.springframework.web.client.ResourceAccessException;
import org.springframework.web.client.RestClient;
import org.springframework.web.client.RestClientException;

import java.net.ConnectException;
import java.net.NoRouteToHostException;
import java.net.SocketTimeoutException;
import java.net.UnknownHostException;
import java.time.Duration;
import java.util.Arrays;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/**
 * Appelle le service d'EXÉCUTION (conteneurs runner Docker, #116) pour corriger une question Code. Endpoint
 * INTERNE (non exposé par le gateway), authentifié par un jeton partagé {@code X-Internal-Token}.
 * Renvoie le verdict {@code passed} ALIGNÉ sur l'ordre des harnais fournis ; {@code null} en cas
 * d'échec d'appel, et {@link CodeVerificationNoVerdictException} quand le service répond 502
 * {@code sans_verdict} (le conteneur a tourné sans rendre de verdict). {@code QuizService} supprime
 * alors la tentative, ou la garde « à revoir » (relance de l'enseignant en échec, ou plafond
 * d'échecs atteint sur un échec sans verdict ou sur un quiz sans reprise — cf.
 * QuizService#failGrading).
 *
 * <p>Un service INJOIGNABLE (connexion refusée, nom introuvable : il redémarre ou n'a pas fini de
 * démarrer) est retenté pendant {@code app.execution-service.unreachable-retry-ms} avant de
 * rendre {@code null} : la requête n'est jamais partie, donc rien n'a pu être corrigé deux fois.
 */
@Component
public class ExecutionClient {

    private static final Logger log = LoggerFactory.getLogger(ExecutionClient.class);

    private final String baseUrl;
    private final String internalToken;
    private final long connectTimeoutMs;
    private final long baseReadTimeoutMs;
    private final long perTestReadTimeoutMs;
    private final long internalQueueWaitMs;
    private final long interpretedBudgetMs;
    private final long unreachableRetryMs;

    /** Pause entre deux essais de connexion ; remplaçable dans les tests. */
    @FunctionalInterface
    interface Sleeper {
        void sleep(long millis) throws InterruptedException;
    }

    Sleeper sleeper = Thread::sleep;

    /** Première pause entre deux essais de connexion, doublée jusqu'à {@link #RETRY_MAX_DELAY_MS}. */
    static final long RETRY_FIRST_DELAY_MS = 1_000;
    static final long RETRY_MAX_DELAY_MS = 10_000;

    /** Budget serveur par défaut (tests et appelants hérités) : 15 min, comme execution-service. */
    public ExecutionClient(String baseUrl, String internalToken, long connectTimeoutMs,
            long baseReadTimeoutMs, long perTestReadTimeoutMs, long internalQueueWaitMs) {
        this(baseUrl, internalToken, connectTimeoutMs, baseReadTimeoutMs, perTestReadTimeoutMs,
                internalQueueWaitMs, DEFAULT_EXEC_BUDGET_MS);
    }

    /** Sans nouvel essai de connexion (tests et appelants hérités). */
    public ExecutionClient(String baseUrl, String internalToken, long connectTimeoutMs,
            long baseReadTimeoutMs, long perTestReadTimeoutMs, long internalQueueWaitMs,
            long interpretedBudgetMs) {
        this(baseUrl, internalToken, connectTimeoutMs, baseReadTimeoutMs, perTestReadTimeoutMs,
                internalQueueWaitMs, interpretedBudgetMs, 0);
    }

    @org.springframework.beans.factory.annotation.Autowired
    public ExecutionClient(
            @Value("${app.execution-service.internal-url:http://localhost:8084}") String baseUrl,
            @Value("${app.internal.token}") String internalToken,
            @Value("${app.execution-service.connect-timeout-ms:3000}") long connectTimeoutMs,
            @Value("${app.execution-service.read-timeout-ms:10000}") long baseReadTimeoutMs,
            @Value("${app.execution-service.per-test-timeout-ms:20000}") long perTestReadTimeoutMs,
            @Value("${app.execution-service.internal-queue-wait-ms:${EXEC_INTERNAL_QUEUE_WAIT_MS:120000}}") long internalQueueWaitMs,
            // MÊME variable d'environnement qu'execution-service (.env commun), comme
            // internal-queue-wait-ms ci-dessus : un miroir PLUS COURT que le budget réel du
            // serveur ferait abandonner une correction encore en cours (#216). Ce câblage
            // supprime la divergence par OUBLI, pas toute divergence possible : la poser dans
            // le bloc `environment:` d'un seul service, ou surcharger la propriété Spring d'un
            // seul côté, la rétablit. D'où l'avertissement dans .env.example et le compose.
            @Value("${app.execution-service.interpreted-budget-ms:${EXEC_INTERPRETED_BUDGET_MS:900000}}") long interpretedBudgetMs,
            // Durée pendant laquelle un execution-service INJOIGNABLE est retenté avant d'abandonner
            // la correction. Sans elle, son redémarrage (docker compose restart, update.sh, hôte
            // qui redémarre avec core prêt le premier) vidait la file de corrections en quelques
            // secondes : chaque refus de connexion supprimait une tentative. 0 = aucun nouvel essai.
            @Value("${app.execution-service.unreachable-retry-ms:120000}") long unreachableRetryMs) {
        this.baseUrl = baseUrl;
        this.internalToken = internalToken;
        this.connectTimeoutMs = connectTimeoutMs;
        // Réglages NÉGATIFS ramenés à 0 : soustraits du miroir, ils le raccourcissaient sous le
        // pire cas serveur (#216). 0 est aussi ce qu'en fait execution-service : un budget
        // interprété négatif y laisse partir le premier harnais (échéance déjà passée), soit
        // exactement le plafond d'une unité ; une attente de file négative l'empêche de démarrer.
        // per-test-timeout-ms n'a pas besoin de plancher : il n'entre que dans
        // max(per-test, temps limite + marge), dont l'autre terme est toujours positif.
        this.baseReadTimeoutMs = Math.max(0, baseReadTimeoutMs);
        this.perTestReadTimeoutMs = perTestReadTimeoutMs;
        this.internalQueueWaitMs = Math.max(0, internalQueueWaitMs);
        this.interpretedBudgetMs = Math.max(0, interpretedBudgetMs);
        // Plafonné à ce que Duration convertit en nanosecondes : au-delà (Long.MAX_VALUE pour
        // « retenter sans fin »), toNanos() levait une ArithmeticException hors de tout try, et
        // TOUTE correction échouait. ~292 ans : sans fin en pratique.
        this.unreachableRetryMs = Math.min(Math.max(0, unreachableRetryMs), MAX_UNREACHABLE_RETRY_MS);
    }

    /** Plus longue durée de nouvel essai représentable en nanosecondes (cf. le constructeur). */
    static final long MAX_UNREACHABLE_RETRY_MS = Long.MAX_VALUE / 1_000_000;

    /**
     * Délai d'attente de la réponse (#31, #216), modélisé sur le PIRE CAS réel du runner (#116) :
     * <ul>
     *   <li><b>Interprétés/SQL/vues</b> — une place et un conteneur PAR unité : chaque unité
     *       paie l'attente de file ({@code app.exec.internal-queue-wait-ms}, 120 s par défaut —
     *       variable PARTAGÉE avec execution-service via le {@code .env} commun,
     *       {@code EXEC_INTERNAL_QUEUE_WAIT_MS}, comme {@code EXEC_INTERPRETED_BUDGET_MS} pour
     *       le budget serveur : surcharger l'une ou l'autre d'un côté impose la même valeur de
     *       l'autre), plus {@code max(per-test-timeout-ms, temps limite + marge)}, plus le
     *       MUR du runner (75 s : démarrage du conteneur, compilation exec — tsc compris), plus
     *       le cycle de vie du conteneur HORS mur ({@code CONTAINER_LIFECYCLE_MS}, 485 s au pire :
     *       appels au démon bornés par {@code DockerSandbox.RESPONSE_TIMEOUT} et
     *       {@code CONNECTION_TIMEOUT}, lecture des journaux, suppression) ;</li>
     *   <li><b>Compilés</b> — UN conteneur pour tout le job : une seule attente de file, puis le
     *       miroir du mur de DockerEvaluator (30 s + (N+2) × (run planché VM + 10 s + compilations
     *       × 90 s + 5 s d'inventaire {@code javap}) par tentative, 3 compilations par cas en
     *       Java et 2 ailleurs, 1 tentative en Java et 2 ailleurs (Rust : API de l'énoncé, puis
     *       celle du code soumis ; C#, C, C++ et Go n'en font qu'une — surestimation assumée, qui
     *       couvre aussi la seconde lecture go/types d'un cas Go) ;
     *       en C/C++, + 30 s d'outils par tentative — sondes des noms réservés et {@code nm} ; la
     *       seconde lecture clang du cas tient dans la seconde tentative — et + 10 s de marge par
     *       job ; hors Java, + 90 s de compilation
     *       seule du code soumis par job ; et par cas la contre-vérification directe, un run et
     *       une compilation, plus une seconde compilation en repli, + 30 s de sonde en C/C++), plafonné à 15 min, plus UNE fois le
     *       cycle de vie du conteneur hors mur (485 s).</li>
     * </ul>
     * Surestimer est sans danger (la correction tourne en tâche de fond) ; sous-estimer supprime
     * la tentative d'un étudiant pendant une correction encore en cours — le bug de #216.
     * {@code per-test-timeout-ms} est désormais un réglage de CORE seul (l'homologue serveur a
     * disparu avec Piston).
     */
    long readTimeoutMs(String language, int workUnits, Integer execTimeoutMs) {
        // Invariant anti-#216 : budget client ≥ PIRE CAS serveur, modélisé d'après le vrai
        // contrat du runner (#116) — surestimer est sans danger (correction asynchrone),
        // sous-estimer supprime la tentative d'un étudiant pendant une correction en cours.
        long run = execTimeoutMs == null ? DEFAULT_RUN_MS
                : Math.min(Math.max(execTimeoutMs, 1), 60_000);
        if (compiled(language)) {
            // UN conteneur pour tout le job (une seule attente de file, une seule place) :
            // miroir du mur de DockerEvaluator — 30 s de base + (N cas + 2 canaris) ×
            // (10 s de marge + tentatives × (run planché VM + compilations × 90 s + 5 s
            // d'inventaire)), plus la compilation seule du code soumis hors Java (#116).
            // CHAQUE terme du perCase serveur doit avoir son miroir ici : il est multiplié par
            // le nombre de cas, donc en oublier un creuse un écart proportionnel.
            long cases = (Math.max(workUnits, 2) + 2L) / 2;   // unités 2N+2 → N+2
            long perRun = vmLanguage(language) ? Math.max(run, VM_FLOOR_MS) : run;
            // Plafonné par le MUR du serveur (DockerEvaluator.MAX_WALL_MS) : au-delà, le
            // conteneur est tué de toute façon. Sans ce miroir, 100 harnais donnaient un délai
            // de plusieurs heures pendant lesquelles un fil de correction serait resté épinglé si le démon se
            // bloquait sans fermer la socket.
            // Nombre de COMPILATIONS par cas : le chemin NON FALSIFIABLE (#116, harnais booléen)
            // compile le noteur ET le code soumis séparément, et trois fois en Java, où les
            // signatures sont lues sur les classes compilées. On prend ici le PIRE CAS sans
            // regarder la forme des harnais : surestimer fait attendre core un peu plus que le
            // serveur, sous-estimer le ferait renoncer AVANT lui et supprimer une tentative
            // encore en correction — le bug de #216. Le plafond EVAL_MAX_WALL_MS borne les deux.
            // Normalisé comme compiled()/vmLanguage()/sqlLanguage() : un nom stocké avec une
            // espace ou une casse inhabituelle restait reconnu comme compilé mais retombait à 2
            // compilations, donc à un miroir plus court que le mur — la régression #216.
            boolean javaRunner = "java".equals(language == null ? ""
                    : language.trim().toLowerCase(java.util.Locale.ROOT));
            long compiles = javaRunner ? 3 : 2;
            // Hors Java (#116) : DEUX tentatives par cas (Rust : API du code de départ, puis repli
            // sur celle du code soumis, que l'étudiant peut forcer ; C#, C, C++ et Go n'en font
            // qu'une, le double est une SURESTIMATION, sans danger, qui couvre aussi la seconde
            // lecture go/types d'un cas Go) et une compilation SEULE du
            // code soumis par job — miroir de attemptsPerCase/toolsPerJobMs de DockerEvaluator.
            long attempts = javaRunner ? 1 : 2;
            // C/C++ : les OUTILS autour des compilations (sondes des noms réservés, `nm` et deux
            // lectures clang par cas), miroir de toolsPerCaseMs : la seconde lecture clang (5 s)
            // tient dans la seconde tentative comptée ici, et C_PREPROCESS_SLACK_MS reste une marge.
            boolean cTools = cFamily(language);
            long serverWall = Math.min(EVAL_BASE_MS + (cTools ? C_PREPROCESS_SLACK_MS : 0)
                    + (javaRunner ? 0 : COMPILE_SLACK_MS)
                    + cases * (EVAL_CASE_MARGIN_MS + attempts * (perRun + compiles * COMPILE_SLACK_MS
                    + LIST_SLACK_MS + (cTools ? C_TOOLS_SLACK_MS : 0))
                    // Contre-vérification directe d'un cas en échec : une compilation et un run
                    // de plus, et une seconde compilation en repli (les essais se partagent ces
                    // deux délais) — miroir de crossCheckMs, sonde C/C++ comprise.
                    + perRun + 2 * COMPILE_SLACK_MS + (cTools ? C_TOOLS_SLACK_MS : 0)), EVAL_MAX_WALL_MS);
            return httpReadTimeout(add(add(baseReadTimeoutMs, internalQueueWaitMs),
                    serverWall + RUN_MARGIN_MS + CONTAINER_LIFECYCLE_MS));
        }
        // Interprétés/SQL/vues : UNE place et UN conteneur PAR UNITÉ — chaque unité paie
        // l'attente de file et le mur du runner (75 s, miroir de WALL_OVERHEAD_MS : démarrage
        // du conteneur et compilation exec, tsc compris) en plus de son temps limite.
        long perUnit = add(Math.max(perTestReadTimeoutMs, run + RUN_MARGIN_MS),
                EXEC_WALL_SLACK_MS + CONTAINER_LIFECYCLE_MS);
        long perUnitWithQueue = add(perUnit, internalQueueWaitMs);
        // Plafonné par le BUDGET GLOBAL du serveur (app.exec.interpreted-budget-ms) : passé son
        // échéance, les harnais restants ne sont plus lancés. Le budget est consulté AVANT
        // chaque harnais, donc un harnais déjà parti le dépasse d'une unité — de DEUX en SQL
        // (phases isolées) ; ce dépassement est AJOUTÉ, sans quoi le client renoncerait avant le
        // serveur et supprimerait une tentative encore en correction (le bug de #216).
        // Sans ce plafond, 100 harnais Python donnaient de l'ordre d'une journée de délai, pendant lesquelles
        // un fil de correction restait épinglé si execution-service pendait sans fermer la socket — le
        // chemin compilé, lui, était déjà borné par EVAL_MAX_WALL_MS.
        long overshootUnits = sqlLanguage(language) ? 2 : 1;
        long serverWork = Math.min(multiply(Math.max(workUnits, 1), perUnitWithQueue),
                add(interpretedBudgetMs, multiply(overshootUnits, perUnitWithQueue)));
        return httpReadTimeout(add(baseReadTimeoutMs, serverWork));
    }

    /**
     * Plus long délai de lecture applicable : {@code SimpleClientHttpRequestFactory} le convertit
     * en {@code int} (millisecondes) pour {@code HttpURLConnection}. Un délai au-delà était
     * TRONQUÉ (conversion l2i) — un budget serveur de {@code Long.MAX_VALUE}, qu'execution-service
     * accepte, donnait quelques minutes de délai pour une correction qui peut durer bien plus,
     * et core supprimait la tentative pendant qu'elle tournait (#216). ~24,8 jours : en pratique
     * « attendre la réponse du serveur ».
     */
    static final long MAX_READ_TIMEOUT_MS = Integer.MAX_VALUE;

    /** Délai borné à {@link #MAX_READ_TIMEOUT_MS} (jamais tronqué par la conversion en int). */
    private static long httpReadTimeout(long ms) {
        return Math.min(ms, MAX_READ_TIMEOUT_MS);
    }

    /**
     * Addition SATURÉE : les réglages partagés avec execution-service (budget interprété, attente
     * de file) acceptent des valeurs énormes, jusqu'à {@code Long.MAX_VALUE} ; une addition qui
     * déborde rendait un délai NÉGATIF ou minuscule au lieu d'« illimité ». Tout débordement
     * sature vers le HAUT : surestimer le délai est sans danger (correction asynchrone), le
     * sous-estimer est le bug de #216.
     */
    private static long add(long a, long b) {
        try {
            return Math.addExact(a, b);
        } catch (ArithmeticException e) {
            return Long.MAX_VALUE;
        }
    }

    /** Multiplication SATURÉE vers le haut (cf. {@link #add}). */
    private static long multiply(long a, long b) {
        try {
            return Math.multiplyExact(a, b);
        } catch (ArithmeticException e) {
            return Long.MAX_VALUE;
        }
    }

    /** Marge par unité au-delà du temps limite du prof (collecte, va-et-vient). */
    private static final long RUN_MARGIN_MS = 5_000;

    /** Temps limite par défaut quand la question n'en fixe pas (défaut du superviseur). */
    private static final long DEFAULT_RUN_MS = 10_000;

    /** Mur du mode exec PAR UNITÉ — miroir de {@code RunnerExec.WALL_OVERHEAD_MS} (75 s) :
     * démarrage du conteneur et compilation exec (tsc…), le temps limite s'y ajoute. */
    private static final long EXEC_WALL_SLACK_MS = 75_000;

    /** Base du conteneur de notation compilée — miroir de {@code BASE_OVERHEAD_MS} (30 s). */
    private static final long EVAL_BASE_MS = 30_000;

    /** Marge par cas de notation — miroir de {@code PER_CASE_OVERHEAD_MS} (10 s). */
    private static final long EVAL_CASE_MARGIN_MS = 10_000;

    /** Budget de compilation PAR CAS — miroir de {@code COMPILE_TIMEOUT_S} du superviseur. */
    private static final long COMPILE_SLACK_MS = 90_000;

    /**
     * Lecture des signatures PAR CAS ({@code javap -p}, chemin Java) — miroir de
     * {@code LIST_BUDGET_MS} de DockerEvaluator et de {@code LIST_TIMEOUT_S} du superviseur.
     * Ce terme est PROPORTIONNEL
     * au nombre de cas : l'omettre rendait le miroir plus court que le mur réel, et le read
     * timeout expirait pendant une notation encore en cours — le bug de #216.
     */
    private static final long LIST_SLACK_MS = 5_000;

    /**
     * Outils C/C++ PAR CAS — miroir de {@code C_TOOLS_BUDGET_MS} de DockerEvaluator (sondes des
     * noms réservés, 20 s en tout, et {@code nm}, 10 s : {@code C_PROBE_BUDGET_S} et
     * {@code NM_TIMEOUT_S} du superviseur). Proportionnel au nombre de cas, comme LIST_SLACK_MS.
     */
    private static final long C_TOOLS_SLACK_MS = 30_000;

    /**
     * Marge UNE fois par job C/C++ (le préprocesseur seul d'avant #116, retiré du superviseur :
     * gardée, surestimer est sans danger).
     */
    private static final long C_PREPROCESS_SLACK_MS = 10_000;

    /** C ou C++ : langages dont le superviseur lance des outils autour des compilations. */
    static boolean cFamily(String language) {
        String lang = language == null ? "" : language.trim().toLowerCase(Locale.ROOT);
        return switch (lang) {
            case "c", "c++", "cpp", "cplusplus" -> true;
            default -> false;
        };
    }

    /** Mur maximal d'un conteneur de notation — miroir de {@code DockerEvaluator.MAX_WALL_MS}. */
    private static final long EVAL_MAX_WALL_MS = 15 * 60_000;

    /**
     * Budget global de la boucle interprétée/SQL/vues d'execution-service, par défaut : miroir
     * d'{@code app.exec.interpreted-budget-ms} (15 min). La valeur effective vient de la MÊME
     * variable d'environnement que côté serveur ({@code EXEC_INTERPRETED_BUDGET_MS}), cf. le
     * constructeur, et le {@code .env} commun la porte (cf. {@code .env.example}) — la poser
     * dans le bloc {@code environment:} d'un seul service la ferait diverger en silence.
     */
    static final long DEFAULT_EXEC_BUDGET_MS = 15 * 60_000;

    /**
     * Silence maximal du démon Docker par appel — miroir de {@code DockerSandbox.RESPONSE_TIMEOUT}
     * (execution-service, 60 s).
     */
    private static final long DAEMON_RESPONSE_MS = 60_000;

    /**
     * Établissement d'une connexion au démon — miroir de {@code DockerSandbox.CONNECTION_TIMEOUT}
     * (execution-service, 5 s).
     */
    private static final long DAEMON_CONNECT_MS = 5_000;

    /** Lecture des journaux du conteneur — miroir de {@code DockerSandbox.logReadTimeout} (30 s). */
    private static final long LOG_READ_MS = 30_000;

    /**
     * Appels au démon HORS mur dans {@code DockerSandbox.run}, chacun borné par
     * {@code CONNECTION_TIMEOUT} + {@code RESPONSE_TIMEOUT} : {@code info} (plafond des CPU),
     * {@code create}, copie du job, {@code start}, puis après le mur {@code exitCodeIfStopped} et
     * {@code oomKilled}, et la suppression du {@code finally}, qui précède la réponse HTTP.
     * L'attente {@code /wait} tombe dans le mur, la connexion des journaux dans
     * {@code logReadTimeout}.
     *
     * <p>{@code info} : AU PLUS UN par exécution, en général aucun — la lecture est préchauffée
     * au démarrage ({@code DockerSandbox.warmUpCpuLimit}, par {@code OrphanSweeper}), puis gardée ;
     * après un échec, nouvel essai au plus toutes les 60 s ({@code DockerSandbox.CPU_READ_RETRY}),
     * et une exécution n'attend jamais une lecture déjà en cours ailleurs. Ce compte de 7 repose
     * sur cette garantie de {@code DockerSandbox} : une lecture qui se répéterait ou se
     * sérialiserait entre exécutions le rendrait faux.
     */
    private static final int DAEMON_CALLS_OUTSIDE_WALL = 7;

    /**
     * Cycle de vie d'UN conteneur HORS de son mur, pire cas d'un démon lent (chaque appel juste
     * sous ses bornes) : 7 × (5 + 60) + 30 = 485 s, 8 min 5 s. Payé une fois par conteneur — une
     * fois par job compilé, une fois par unité interprétée (et donc une fois de plus pour l'unité
     * en vol quand l'échéance du budget serveur tombe : ce budget ne borne que le LANCEMENT des
     * harnais). C'est le même décompte que {@code DockerSandbox.ORPHAN_GRACE_MS}, vu depuis la
     * requête HTTP plutôt que depuis la création du conteneur (d'où {@code info} et la
     * suppression en plus) : changer RESPONSE_TIMEOUT, CONNECTION_TIMEOUT, logReadTimeout ou la
     * liste des appels de {@code run} côté execution-service impose de revoir ce miroir. L'ancien
     * terme de 35 s ne couvrait que des appels rapides : un démon lent mais vivant faisait
     * expirer core avant la réponse, et la tentative était supprimée pendant que la correction
     * tournait encore (#216).
     */
    private static final long CONTAINER_LIFECYCLE_MS =
            DAEMON_CALLS_OUTSIDE_WALL * (DAEMON_CONNECT_MS + DAEMON_RESPONSE_MS) + LOG_READ_MS;

    /** Plancher VM du superviseur (JVM/mono froids) — miroir du mode evaluate. */
    private static final long VM_FLOOR_MS = 10_000;

    /** Langage à machine virtuelle lente au départ (plancher du superviseur). */
    static boolean vmLanguage(String language) {
        String lang = language == null ? "" : language.trim().toLowerCase(Locale.ROOT);
        return switch (lang) {
            case "java", "csharp", "c#", "cs", "c-sharp" -> true;
            default -> false;
        };
    }

    /**
     * Nombre d'unités de travail du sandbox pour corriger {@code harnessCount} harnais en
     * {@code language} — dimensionne le délai d'attente de la réponse :
     * <ul>
     *   <li>un par harnais (interprétés) ;</li>
     *   <li>DEUX par harnais en SQL : un harnais de modification ({@code -- @student}) s'exécute en
     *       deux phases isolées, chacune avec son attente et son conteneur runner. Le mode n'est pas
     *       déduit ici (execution-service l'analyse dans le harnais) : tout harnais SQL compte pour
     *       deux, ce qui ne fait qu'allonger le délai d'une question SQL en lecture seule ;</li>
     *   <li>DEUX par harnais + 2 pour un langage COMPILÉ (#116) : le runner Docker COMPILE puis
     *       exécute chaque cas, et ajoute deux canaris anti-falsification — la compilation (jusqu'à
     *       90 s de budget côté runner) peut dominer le temps d'exécution.</li>
     * </ul>
     */
    static int workUnits(String language, int harnessCount) {
        if (sqlLanguage(language)) {
            return 2 * harnessCount;
        }
        return compiled(language) ? 2 * harnessCount + 2 : harnessCount;
    }

    /**
     * Langage SQL : un harnais de MODIFICATION y vaut deux unites (deux phases isolees), donc un
     * harnais deja lance peut depasser l'echeance du serveur de deux unites, pas d'une.
     */
    static boolean sqlLanguage(String language) {
        String lang = language == null ? "" : language.trim().toLowerCase(Locale.ROOT);
        return lang.equals("sql") || lang.equals("sqlite") || lang.equals("sqlite3");
    }

    /** Langage noté dans le runner compilé (budget de compilation à prévoir côté client). */
    static boolean compiled(String language) {
        String lang = language == null ? "" : language.trim().toLowerCase(Locale.ROOT);
        return switch (lang) {
            case "c", "c++", "cpp", "cplusplus", "go", "golang", "rust",
                 "csharp", "c#", "cs", "c-sharp", "java" -> true;
            default -> false;
        };
    }

    // Client par appel : le délai de lecture dépend du nombre d'appels au sandbox, du temps
    // limite de la question et du langage. Un sandbox injoignable ou bloqué échoue proprement
    // (→ null) plutôt que de faire traîner le thread indéfiniment.
    private RestClient restClient(long readTimeoutMs) {
        SimpleClientHttpRequestFactory factory = new SimpleClientHttpRequestFactory();
        factory.setConnectTimeout(Duration.ofMillis(connectTimeoutMs));
        factory.setReadTimeout(Duration.ofMillis(readTimeoutMs));
        return RestClient.builder().requestFactory(factory).build();
    }

    /** Un harnais à exécuter (nom + code + poids). */
    public record Harness(String name, String harnessCode, int weight) {}

    /**
     * Verdict renvoyé par execution-service : {@code passed}, l'ordre, et la raison d'un échec
     * pour l'étudiant (#116). {@code detail} (diagnostic brut, peut citer le harnais) ne sert
     * qu'à la sonde de publication, montrée à l'enseignant.
     */
    private record Verdict(String name, int weight, boolean passed, String detail, String reason,
            String reasonDetail) {}

    /** Surcharge sans temps limite (défaut du sandbox). */
    public List<Boolean> evaluate(String language, String code, List<Harness> harnesses) {
        return evaluate(language, code, harnesses, null);
    }

    /**
     * Exécute {@code code} contre {@code harnesses} dans {@code language} ; renvoie la liste des
     * verdicts (true = réussi) dans le MÊME ordre que {@code harnesses}, ou {@code null} en cas
     * d'échec d'appel. Lève {@link CodeVerificationNoVerdictException} sur un 502
     * {@code sans_verdict}, et {@link GradingInterruptedException} si core s'arrête pendant la pause
     * entre deux essais d'un service injoignable.
     */
    public List<Boolean> evaluate(String language, String code, List<Harness> harnesses, Integer timeoutMs) {
        return evaluate(language, code, harnesses, timeoutMs, null);
    }

    /**
     * Comme {@link #evaluate(String, String, List, Integer)}, avec le code de départ de la question
     * ({@code null} s'il n'y en a pas). execution-service ne refuse pas comme « Nom réservé » une
     * fonction que ce code déclare : c'est celle que l'énoncé impose, même nommée {@code sum} ou
     * {@code max} (#22).
     */
    public List<Boolean> evaluate(String language, String code, List<Harness> harnesses, Integer timeoutMs,
            String startCode) {
        List<CodeVerdict> verdicts = grade(language, code, harnesses, timeoutMs, startCode);
        return verdicts == null ? null : verdicts.stream().map(CodeVerdict::passed).toList();
    }

    /**
     * Comme {@link #evaluate(String, String, List, Integer, String)}, avec la raison de chaque
     * échec, montrée à l'étudiant (#116). Utilisé par la correction.
     */
    public List<CodeVerdict> grade(String language, String code, List<Harness> harnesses, Integer timeoutMs,
            String startCode) {
        // Défense en profondeur : la valeur vient de la BD (normalisée à l'écriture par
        // QuizService), mais une ligne aberrante ne doit ni gonfler le budget de lecture ni
        // atteindre execution-service telle quelle.
        Integer timeout = boundedTimeout(timeoutMs);
        Map<String, Object> body = requestBody(language, code, harnesses, timeout, startCode);
        long readTimeout = readTimeoutMs(language, workUnits(language, harnesses.size()), timeout);
        // Peut déborder pour un réglage géant : l'écart (retryDeadline - nanoTime()) lu plus bas
        // reste juste, comme toute comparaison de nanoTime par différence.
        long retryDeadline = System.nanoTime() + Duration.ofMillis(unreachableRetryMs).toNanos();
        long delay = RETRY_FIRST_DELAY_MS;
        while (true) {
            try {
                Verdict[] verdicts = post(body, readTimeout);
                if (verdicts == null) return null;
                return Arrays.stream(verdicts)
                        .map(v -> new CodeVerdict(v.passed(), v.reason(), v.reasonDetail())).toList();
            } catch (RestClientException e) {
                long remainingMs = Duration.ofNanos(retryDeadline - System.nanoTime()).toMillis();
                String review = reviewReason(e);
                if (review != null) {
                    // Un harnais n'a pas pu tourner sans faute avérée du code soumis (#116) :
                    // ni une note ni une panne, la tentative va à l'enseignant.
                    log.warn("Exécution du code (langage {}) à revoir : {}", language, review);
                    throw new CodeVerificationNeedsReviewException(review, reviewCaseReasons(e));
                }
                if (noVerdict(e)) {
                    // Le conteneur a TOURNÉ sans rendre de verdict : échec compté par étudiant
                    // et par quiz (#116, S4), jamais retenté ici.
                    log.warn("Exécution du code (langage {}) sans verdict : {}", language, e.getMessage());
                    throw new CodeVerificationNoVerdictException();
                }
                if (!unreachable(e) || remainingMs <= 0) {
                    log.warn("Exécution du code (langage {}) échouée : {}", language, e.getMessage());
                    return null;
                }
                log.warn("execution-service injoignable ({}) : nouvel essai dans {} ms",
                        e.getMessage(), Math.min(delay, remainingMs));
                try {
                    sleeper.sleep(Math.min(delay, remainingMs));
                } catch (InterruptedException interrupted) {
                    // Arrêt de core : on n'attend plus. PAS `null` : l'appelant y lirait un sandbox
                    // indisponible et SUPPRIMERAIT la tentative, alors qu'aucune correction n'a
                    // commencé — elle doit rester « pending » pour la reprise au démarrage.
                    Thread.currentThread().interrupt();
                    throw new GradingInterruptedException();
                }
                delay = Math.min(delay * 2, RETRY_MAX_DELAY_MS);
            }
        }
    }

    /** Temps limite borné (défense en profondeur), ou {@code null} : défaut du sandbox. */
    private static Integer boundedTimeout(Integer timeoutMs) {
        return timeoutMs == null || timeoutMs <= 0 ? null : Math.min(timeoutMs, 60_000);
    }

    /** Corps de {@code /internal/exec/evaluate}, commun à la correction et à la sonde. */
    private static Map<String, Object> requestBody(String language, String code, List<Harness> harnesses,
            Integer timeout, String startCode) {
        Map<String, Object> body = new LinkedHashMap<>();
        body.put("language", language == null ? "" : language);
        body.put("code", code == null ? "" : code);
        // Nom vide ou absent → « cas N » : execution-service exige un nom (@NotBlank), et Map.of
        // levait sur un null. Dans les deux cas, chaque correction de la question échouait.
        List<Map<String, Object>> cases = new java.util.ArrayList<>();
        for (int i = 0; i < harnesses.size(); i++) {
            Harness h = harnesses.get(i);
            String name = h.name() == null || h.name().isBlank() ? "cas " + (i + 1) : h.name();
            cases.add(Map.of("name", name, "harnessCode", h.harnessCode() == null ? "" : h.harnessCode(),
                    "weight", h.weight()));
        }
        body.put("testCases", cases);
        if (timeout != null) body.put("timeoutMs", timeout);
        if (startCode != null) body.put("startCode", startCode);
        return body;
    }

    private Verdict[] post(Map<String, Object> body, long readTimeout) {
        return restClient(readTimeout).post()
                .uri(baseUrl + "/internal/exec/evaluate")
                .header("X-Internal-Token", internalToken)
                .contentType(MediaType.APPLICATION_JSON)
                .body(body)
                .retrieve()
                .body(Verdict[].class);
    }

    /** Verdict d'un cas sondé : réussi, et le détail d'execution-service (stderr, diagnostic). */
    public record CaseVerdict(String name, boolean passed, String detail) {}

    /**
     * Sonde d'une question (#116) : son CODE DE DÉPART joué contre ses harnais, par le chemin
     * de la correction, UN essai, en {@code maxReadMs} au plus (≥ 1) — {@code Long.MAX_VALUE} :
     * le budget du serveur seul (la sonde de fond de QuizHarnessGuard). Rend les verdicts dans
     * l'ordre des harnais. Un 502 {@code a_revoir} (un harnais n'a pas pu tourner) rend chaque
     * cas jugé ({@code cases}), ou, d'un execution-service antérieur, le seul cas en cause
     * rattaché par le préfixe « <nom> : » de la raison ({@code name} null s'il n'est pas
     * reconnu). Un 502 {@code sans_verdict} ne prouve rien : liste vide. Toute autre issue
     * (indisponible, saturé, injoignable, délai) lève {@link CodeVerificationUnavailableException}.
     */
    public List<CaseVerdict> probe(String language, String startCode, List<Harness> harnesses,
            Integer timeoutMs, long maxReadMs) {
        Integer timeout = boundedTimeout(timeoutMs);
        Map<String, Object> body = requestBody(language, startCode, harnesses, timeout, startCode);
        long readTimeout = Math.max(1, Math.min(maxReadMs,
                probeServerBudgetMs(language, harnesses.size(), timeoutMs)));
        try {
            Verdict[] verdicts = post(body, readTimeout);
            if (verdicts == null) throw new CodeVerificationUnavailableException();
            return Arrays.stream(verdicts).map(v -> new CaseVerdict(v.name(), v.passed(), v.detail())).toList();
        } catch (RestClientException e) {
            if (noVerdict(e)) return List.of();
            String review = reviewReason(e);
            if (review == null) {
                log.warn("Sonde des harnais (langage {}) sans réponse : {}", language, e.getMessage());
                throw new CodeVerificationUnavailableException();
            }
            List<CaseVerdict> cases = reviewCases(e);
            if (!cases.isEmpty()) return cases;
            List<String> names = requestNames(body);
            List<Integer> matches = new java.util.ArrayList<>();
            for (int i = 0; i < names.size(); i++) {
                if (review.startsWith(names.get(i) + " : ")) matches.add(i);
            }
            if (matches.size() != 1) return List.of(new CaseVerdict(null, false, review));
            String name = names.get(matches.get(0));
            return List.of(new CaseVerdict(name, false, review.substring(name.length() + 3)));
        }
    }

    /**
     * Pire durée, côté execution-service, de la sonde d'une question à {@code harnessCount}
     * harnais (le budget de lecture de la correction) : le délai de lecture de la sonde de fond.
     */
    long probeServerBudgetMs(String language, int harnessCount, Integer timeoutMs) {
        return readTimeoutMs(language, workUnits(language, harnessCount), boundedTimeout(timeoutMs));
    }

    /**
     * Raison de chaque cas d'un 502 {@code a_revoir} (propriété {@code cases}, champ
     * {@code reason}, null pour un cas réussi), vide si absente ou illisible.
     */
    private static List<String> reviewCaseReasons(RestClientException e) {
        try {
            JsonNode cases = JSON.readTree(((HttpServerErrorException) e).getResponseBodyAsString()).path("cases");
            List<String> out = new java.util.ArrayList<>();
            for (JsonNode c : cases) {
                out.add(c.path("reason").isTextual() ? c.path("reason").asText() : null);
            }
            return out;
        } catch (JsonProcessingException | RuntimeException unreadable) {
            return List.of();
        }
    }

    /** Cas jugés d'un 502 {@code a_revoir} (propriété {@code cases}), vide si absente. */
    private static List<CaseVerdict> reviewCases(RestClientException e) {
        try {
            JsonNode cases = JSON.readTree(((HttpServerErrorException) e).getResponseBodyAsString()).path("cases");
            List<CaseVerdict> out = new java.util.ArrayList<>();
            for (JsonNode c : cases) {
                out.add(new CaseVerdict(c.path("name").asText(null), false, c.path("detail").asText("")));
            }
            return out;
        } catch (JsonProcessingException | RuntimeException unreadable) {
            return List.of();
        }
    }

    @SuppressWarnings("unchecked")
    private static List<String> requestNames(Map<String, Object> body) {
        return ((List<Map<String, Object>>) body.get("testCases")).stream()
                .map(c -> (String) c.get("name")).toList();
    }

    /** Propriété et valeur du 502 d'execution-service quand le conteneur n'a rendu aucun verdict. */
    static final String CAUSE = "cause";
    static final String NO_VERDICT = "sans_verdict";
    static final String NEEDS_REVIEW = "a_revoir";
    /** Plafond du diagnostic gardé (colonne Attempt.review_reason). */
    static final int MAX_REVIEW_REASON = 2000;
    private static final ObjectMapper JSON = new ObjectMapper();

    /**
     * Le 502 d'execution-service porte-t-il la cause {@code sans_verdict} (le conteneur a tourné sans
     * rendre de verdict) ? Tout autre échec — sandbox indisponible, corps illisible, autre statut —
     * reste une indisponibilité, qui ne compte pas.
     */
    static boolean noVerdict(RestClientException e) {
        if (!(e instanceof HttpServerErrorException server)
                || server.getStatusCode().value() != HttpStatus.BAD_GATEWAY.value()) {
            return false;
        }
        try {
            return NO_VERDICT.equals(JSON.readTree(server.getResponseBodyAsString()).path(CAUSE).asText());
        } catch (JsonProcessingException | RuntimeException unreadable) {
            return false;
        }
    }

    /**
     * Diagnostic d'un 502 de cause {@code a_revoir} (un harnais n'a pas pu tourner, #116), ou
     * {@code null} pour toute autre réponse. Le diagnostic est le {@code detail} du ProblemDetail,
     * borné ; absent, un texte générique le remplace (la cause seule suffit à garder la tentative).
     */
    static String reviewReason(RestClientException e) {
        if (!(e instanceof HttpServerErrorException server)
                || server.getStatusCode().value() != HttpStatus.BAD_GATEWAY.value()) {
            return null;
        }
        try {
            JsonNode root = JSON.readTree(server.getResponseBodyAsString());
            if (!NEEDS_REVIEW.equals(root.path(CAUSE).asText())) {
                return null;
            }
            String detail = root.path("detail").asText("");
            if (detail.isBlank()) {
                detail = "Un harnais n'a pas pu être exécuté";
            }
            return detail.length() <= MAX_REVIEW_REASON ? detail : detail.substring(0, MAX_REVIEW_REASON);
        } catch (JsonProcessingException | RuntimeException unreadable) {
            return null;
        }
    }

    /**
     * L'appel a-t-il échoué AVANT d'atteindre execution-service (connexion refusée, hôte ou nom
     * introuvable, connexion non établie dans le délai) ? Seul cas retenté : la requête n'est pas
     * partie, donc aucune correction n'a pu commencer. Un délai de LECTURE dépassé ou une réponse
     * d'erreur n'en font pas partie — la correction a pu tourner, et la relancer occuperait une
     * place du sandbox une seconde fois.
     */
    static boolean unreachable(RestClientException e) {
        if (!(e instanceof ResourceAccessException)) {
            return false;
        }
        for (Throwable cause = e.getCause(); cause != null; cause = cause.getCause()) {
            if (cause instanceof ConnectException || cause instanceof UnknownHostException
                    || cause instanceof NoRouteToHostException) {
                return true;
            }
            // Le JDK lève le même type pour les deux délais ; seul le message les distingue
            // (« Connect timed out » / « Read timed out »). Un message inattendu n'est PAS
            // retenté : l'erreur va dans le sens sûr.
            if (cause instanceof SocketTimeoutException && cause.getMessage() != null
                    && cause.getMessage().toLowerCase(Locale.ROOT).contains("connect")) {
                return true;
            }
        }
        return false;
    }

}
